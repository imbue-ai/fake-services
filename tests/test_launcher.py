"""The real launcher on small seeds. Skipped on a machine without node or the launcher's npm
packages (`just minds-evals-external-services-install`)."""

import base64
import email
import json
import re
import time
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from typing import Any

import httpx2
import pytest

from imbue.minds_evals.conftest import EXTERNAL_SERVICES_TEST_FAULTS
from imbue.minds_evals.conftest import EXTERNAL_SERVICES_TEST_GOOGLE_FAULTS
from imbue.minds_evals.conftest import EXTERNAL_SERVICES_TEST_LINEAR_REQUEST_LIMIT
from imbue.minds_evals.conftest import EXTERNAL_SERVICES_TEST_RATE_LIMIT_WINDOW_SECONDS
from imbue.minds_evals.conftest import EXTERNAL_SERVICES_TEST_SCHEDULES
from imbue.minds_evals.conftest import EXTERNAL_SERVICES_TEST_SHIFT_SECONDS
from imbue.minds_evals.conftest import RunningExternalServices
from imbue.minds_evals.errors import TaskAuthoringError
from imbue.minds_evals.external_services import SERVICES
from imbue.minds_evals.external_services import parse_service_seed
from imbue.minds_evals.external_services import parse_service_update
from imbue.minds_evals.external_services import probe_identities
from imbue.minds_evals.external_services import service_named
from imbue.minds_evals.external_services_contract import KnownRecords
from imbue.minds_evals.testing import EXTERNAL_SERVICES_REFUSED_UPDATE_FIXTURE
from imbue.minds_evals.testing import EXTERNAL_SERVICES_SEED_FIXTURE
from imbue.minds_evals.testing import EXTERNAL_SERVICES_UPDATE_FIXTURE
from imbue.minds_evals.testing import external_services_document
from imbue.minds_evals.testing import external_services_fixture_text
from imbue.mngr.utils.polling import wait_for

_SLACK_TOKEN = "xoxb-fake-redwood-slack-token"
_LINEAR_TOKEN = "lin_api_fakeredwoodlineartoken"
_SLACK_HEADERS = {"Authorization": "Bearer {}".format(_SLACK_TOKEN)}
# What the launcher reports a Slack update added or changed, when it was nothing.
_NO_SLACK_CHANGES = {
    "slack_messages": 0,
    "slack_edits": 0,
    "slack_deletions": 0,
    "slack_renames": 0,
    "slack_archives": 0,
    "slack_departures": 0,
}


def _slack(services: RunningExternalServices, method: str, **params: str) -> dict[str, Any]:
    return httpx2.get("{}/api/{}".format(services.slack_url, method), params=params, headers=_SLACK_HEADERS).json()


def _linear(
    services: RunningExternalServices,
    query: str,
    token: str = _LINEAR_TOKEN,
    variables: dict[str, Any] | None = None,
) -> httpx2.Response:
    body: dict[str, Any] = {"query": query} if variables is None else {"query": query, "variables": variables}
    return httpx2.post("{}/graphql".format(services.linear_url), json=body, headers={"Authorization": token})


def _control(services: RunningExternalServices, route: str) -> Any:
    return httpx2.get("{}/_control/{}".format(services.control_url, route)).json()


def _add(services: RunningExternalServices, service_name: str, update_text: str) -> httpx2.Response:
    return httpx2.post("{}/_control/records/{}".format(services.control_url, service_name), content=update_text)


def _add_after(
    services: RunningExternalServices, service_name: str, after: str, update: dict[str, Any]
) -> httpx2.Response:
    """Post a step's update for a service, naming the step it follows as the driver does."""
    return httpx2.post(
        "{}/_control/records/{}".format(services.control_url, service_name),
        params={"after": after},
        content=json.dumps(update),
    )


def _instant(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _issue_titles(services: RunningExternalServices) -> dict[str, str]:
    answer = _linear(services, "{ issues { nodes { identifier title } } }")
    return {issue["identifier"]: issue["title"] for issue in answer.json()["data"]["issues"]["nodes"]}


def _channel_id(services: RunningExternalServices, name: str) -> str:
    channels = _slack(services, "conversations.list", types="public_channel,private_channel")["channels"]
    return next(channel["id"] for channel in channels if channel["name"] == name)


def _shifted(ts: str) -> str:
    seconds, fraction = ts.split(".")
    return "{}.{}".format(int(seconds) + EXTERNAL_SERVICES_TEST_SHIFT_SECONDS, fraction)


def _shifted_iso(stamp: str) -> str:
    """A seed's timestamp as the launcher serves it under the test's shift."""
    moved = _instant(stamp) + timedelta(seconds=EXTERNAL_SERVICES_TEST_SHIFT_SECONDS)
    return moved.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _shifted_seconds(ts: str) -> int:
    return int(ts.split(".")[0]) + EXTERNAL_SERVICES_TEST_SHIFT_SECONDS


def _shifted_date(day: str) -> str:
    """A seed's calendar date as the launcher serves it under the test's shift."""
    return (date.fromisoformat(day) + timedelta(seconds=EXTERNAL_SERVICES_TEST_SHIFT_SECONDS)).isoformat()


# Every key under which a fake serves a record's date, and the instant each names in epoch seconds.
_DATE_KEYS = ("createdAt", "updatedAt", "completedAt", "startDate", "targetDate", "created", "updated", "last_set")


def _served_dates(answer: Any) -> Iterator[float]:
    if isinstance(answer, dict):
        for key, value in answer.items():
            if key in _DATE_KEYS and isinstance(value, str):
                yield _instant(value).timestamp()
            elif key in _DATE_KEYS and isinstance(value, int):
                yield float(value)
            else:
                yield from _served_dates(value)
    elif isinstance(answer, list):
        for item in answer:
            yield from _served_dates(item)
    else:
        # A value outside a date key is no date, and holds none.
        return


def _assert_no_date_is_near_the_wall_clock(*answers: Any) -> None:
    dates = [stamp for answer in answers for stamp in _served_dates(answer)]
    assert dates
    for stamp in dates:
        assert abs(stamp - time.time()) > 24 * 60 * 60, datetime.fromtimestamp(stamp).isoformat()


_LINEAR_DATES_QUERY = (
    "{ organization { createdAt updatedAt } users { nodes { email createdAt updatedAt } } "
    "teams { nodes { key createdAt updatedAt states { nodes { name createdAt updatedAt } } } } "
    "issueLabels { nodes { name createdAt updatedAt } } projects { nodes { name createdAt updatedAt } } "
    "cycles { nodes { name createdAt updatedAt } } }"
)


def _by(nodes: list[dict[str, Any]], key: str) -> dict[str, tuple[str, str]]:
    return {node[key]: (node["createdAt"], node["updatedAt"]) for node in nodes}


_GOOGLE_TOKEN = "ya29.fake-redwood-google-token-morgan"
_THOMAS_GOOGLE_TOKEN = "ya29.fake-redwood-google-token-thomas"
_MORGAN = "morgan.reyes@redwood.example"


def _gmail_get(
    services: RunningExternalServices, path: str, token: str | None = _GOOGLE_TOKEN, **params: str
) -> httpx2.Response:
    headers = {} if token is None else {"Authorization": "Bearer {}".format(token)}
    return httpx2.get("{}/gmail/v1/users/{}".format(services.google_url, path), params=params, headers=headers)


def _gmail(services: RunningExternalServices, path: str, **params: str) -> Any:
    answer = _gmail_get(services, path, **params)
    assert answer.status_code == 200, answer.text
    return answer.json()


def _message_keys(services: RunningExternalServices, mailbox: str = _MORGAN) -> dict[str, str]:
    """Each seeded message's Gmail id by its key, as the state dump holds them."""
    items = _control(services, "state")["google"]["collections"]["google.messages"]["items"]
    return {item["seed_key"]: item["gmail_id"] for item in items if item["user_email"] == mailbox}


def _listed_ids(services: RunningExternalServices, kind: str = "messages", **params: str) -> list[str]:
    return [entry["id"] for entry in _gmail(services, "me/{}".format(kind), **params).get(kind, [])]


def _calendar_get(
    services: RunningExternalServices, path: str, token: str | None = _GOOGLE_TOKEN, **params: str
) -> httpx2.Response:
    # Calendar lives on www.googleapis.com alone, which the shim names for every request it routes.
    headers = {"X-Forwarded-Host": "www.googleapis.com"}
    if token is not None:
        headers["Authorization"] = "Bearer {}".format(token)
    return httpx2.get("{}/calendar/v3/{}".format(services.google_url, path), params=params, headers=headers)


def _headers(message: dict[str, Any]) -> dict[str, str]:
    return {header["name"]: header["value"] for header in message["payload"]["headers"]}


def _userinfo(services: RunningExternalServices, token: str | None = _GOOGLE_TOKEN) -> httpx2.Response:
    headers = {"X-Forwarded-Host": "openidconnect.googleapis.com"}
    if token is not None:
        headers["Authorization"] = "Bearer {}".format(token)
    return httpx2.get("{}/v1/userinfo".format(services.google_url), headers=headers)


def _shifted_ms(stamp: str) -> int:
    return round((datetime.fromisoformat(stamp).timestamp() + EXTERNAL_SERVICES_TEST_SHIFT_SECONDS) * 1000)


def _date_header(moment: datetime) -> str:
    """An instant as a Date header states it, in the zone the instant is in, with the day unpadded as
    Gmail writes it."""
    return "{:%a}, {} {:%b %Y %H:%M:%S %z}".format(moment, moment.day, moment)


def _shifted_date_header(stamp: str) -> str:
    """A seed's date as a Date header serves it under the test's shift, in the offset the seed states."""
    return _date_header(datetime.fromisoformat(stamp) + timedelta(seconds=EXTERNAL_SERVICES_TEST_SHIFT_SECONDS))


def test_the_stores_hold_the_seed_and_nothing_of_the_emulators_own(external_services: RunningExternalServices) -> None:
    identity = _slack(external_services, "auth.test")
    channels = _slack(external_services, "conversations.list")["channels"]
    members = _slack(external_services, "users.list")["members"]
    viewer = _linear(
        external_services, "{ viewer { id name email } organization { name urlKey } users { nodes { email } } }"
    )

    assert (identity["user"], identity["user_id"], identity["team"]) == (
        "morgan.reyes",
        "U0WLQRXH5FM",
        "Redwood Inference",
    )
    assert identity["url"] == "https://redwood.slack.com/"
    # The token's user posted in eng-oncall and never in announcements.
    assert {channel["name"]: channel["is_member"] for channel in channels} == {
        "announcements": False,
        "eng-oncall": True,
    }
    assert next(channel["id"] for channel in channels if channel["name"] == "announcements") == "C0Z2IPZAXKN"
    assert sorted(member["name"] for member in members) == ["claire", "morgan.reyes", "pagerbot"]
    data = viewer.json()["data"]
    assert data["viewer"] == {
        "id": "5485bf92-2976-5129-9b07-bd4c79ca0790",
        "name": "Morgan Reyes",
        "email": "morgan.reyes@redwood.example",
    }
    assert data["organization"] == {"name": "Redwood Inference", "urlKey": "redwood"}
    assert sorted(user["email"] for user in data["users"]["nodes"]) == [
        "morgan.reyes@redwood.example",
        "thomas.baird@redwood.example",
    ]
    # Nothing a workspace agent reads names the harness it is being measured by.
    for answer in (identity, channels, members, data):
        assert "eval" not in json.dumps(answer).lower()
        assert "emulate" not in json.dumps(answer).lower()


def _user_ids(services: RunningExternalServices) -> dict[str, str]:
    return {member["name"]: member["id"] for member in _slack(services, "users.list")["members"]}


def _members(services: RunningExternalServices, channel_name: str) -> set[str]:
    by_id = {user_id: name for name, user_id in _user_ids(services).items()}
    answer = _slack(services, "conversations.members", channel=_channel_id(services, channel_name))
    return {by_id[user_id] for user_id in answer["members"]}


def test_a_channels_members_are_the_users_who_posted_in_it_and_those_it_names(
    external_services: RunningExternalServices,
) -> None:
    seeded = {name: _members(external_services, name) for name in ("announcements", "eng-oncall")}
    added = _add(
        external_services,
        "slack",
        json.dumps(
            {
                "users": [{"name": "olivia_chen", "real_name": "Olivia Chen"}],
                "channels": [
                    {"name": "leads", "is_private": True, "members": ["claire"]},
                    {"name": "quiet", "members": ["pagerbot"]},
                ],
                "messages": [
                    {"channel": "eng-oncall", "user": "olivia_chen", "ts": "1774050000.000000", "text": "Drafted."},
                    {"channel": "leads", "user": "morgan.reyes", "ts": "1774060000.000000", "text": "Sync?"},
                ],
            }
        ),
    )

    assert added.status_code == 200, added.text
    assert seeded == {"announcements": {"claire"}, "eng-oncall": {"pagerbot", "claire", "morgan.reyes"}}
    assert _members(external_services, "eng-oncall") == {"pagerbot", "claire", "morgan.reyes", "olivia_chen"}
    assert _members(external_services, "leads") == {"claire", "morgan.reyes"}
    assert _members(external_services, "quiet") == {"pagerbot"}
    user_ids = _user_ids(external_services)
    channels = {channel["name"]: channel for channel in _slack(external_services, "conversations.list")["channels"]}
    assert {name: (channel["creator"], channel["num_members"]) for name, channel in channels.items()} == {
        "announcements": (user_ids["claire"], 1),
        "eng-oncall": (user_ids["pagerbot"], 4),
        "quiet": (user_ids["pagerbot"], 1),
    }
    # A public channel reads the same to a token whose user never posted in it, as with a Slack user
    # token; the private channel is listed only to its members.
    history = _slack(external_services, "conversations.history", channel=channels["announcements"]["id"])
    assert [message["user"] for message in history["messages"]] == [user_ids["claire"]]
    private = _slack(external_services, "conversations.list", types="private_channel")["channels"]
    assert [channel["name"] for channel in private] == ["leads"]


def test_timestamps_are_shifted_by_the_start_minus_the_anchor(external_services: RunningExternalServices) -> None:
    channel_id = _channel_id(external_services, "eng-oncall")

    history = _slack(external_services, "conversations.history", channel=channel_id)
    issue = _linear(
        external_services, '{ issue(id: "ENG-2") { createdAt updatedAt comments { nodes { createdAt } } } }'
    )

    assert _control(external_services, "health")["shift_ms"] == EXTERNAL_SERVICES_TEST_SHIFT_SECONDS * 1000
    # Newest first, the reply folded into its thread, each ts the seed's plus the shift.
    assert [message["ts"] for message in history["messages"]] == [
        _shifted("1774000000.000000"),
        _shifted("1773900000.000000"),
    ]
    assert history["messages"][1]["reply_count"] == 1
    assert issue.json()["data"]["issue"] == {
        "createdAt": _shifted_iso("2026-03-19T09:00:00.000Z"),
        "updatedAt": _shifted_iso("2026-03-20T12:00:00.000Z"),
        "comments": {"nodes": [{"createdAt": _shifted_iso("2026-03-20T12:00:00.000Z")}]},
    }


def test_every_linear_date_is_the_seeds_or_derived_from_its_records(
    external_services: RunningExternalServices,
) -> None:
    """Only issues and comments state their dates in the fixture seed, besides Morgan's creation: a
    project, cycle, user, label, team and state is dated from the issues and comments around it, and
    the organization from the earliest record of all. Morgan was last updated by the first issue
    they created."""
    data = _linear(external_services, _LINEAR_DATES_QUERY).json()["data"]

    first_issue = _shifted_iso("2026-03-02T09:00:00.000Z")
    assert data["organization"] == {"createdAt": _shifted_iso("2026-01-05T09:00:00.000Z")} | {
        "updatedAt": _shifted_iso("2026-01-05T09:00:00.000Z")
    }
    assert _by(data["users"]["nodes"], "email") == {
        "morgan.reyes@redwood.example": (_shifted_iso("2026-01-05T09:00:00.000Z"), first_issue),
        "thomas.baird@redwood.example": (first_issue, first_issue),
    }
    (team,) = data["teams"]["nodes"]
    assert (team["createdAt"], team["updatedAt"]) == (first_issue, first_issue)
    assert set(_by(team["states"]["nodes"], "name").values()) == {(first_issue, first_issue)}
    assert _by(data["issueLabels"]["nodes"], "name") == {"telemetry": (first_issue, first_issue)}
    # The project's latest record is ENG-2's update and its comment; the cycle's is ENG-1's update.
    assert _by(data["projects"]["nodes"], "name") == {
        "Usage insights": (first_issue, _shifted_iso("2026-03-20T12:00:00.000Z"))
    }
    assert _by(data["cycles"]["nodes"], "name") == {
        "2026-W11": (_shifted_iso("2026-03-09T00:00:00.000Z"), _shifted_iso("2026-03-12T17:00:00.000Z"))
    }
    _assert_no_date_is_near_the_wall_clock(data)


def test_an_update_moves_a_linear_records_update_forward_and_never_its_creation_back(
    external_services: RunningExternalServices,
) -> None:
    before = _linear(external_services, _LINEAR_DATES_QUERY).json()["data"]
    added = _add(
        external_services,
        "linear",
        json.dumps(
            {
                "labels": [{"name": "billing", "created_at": "2025-12-01T10:00:00.000Z"}],
                "issues": [
                    {
                        "identifier": "ENG-30",
                        "team": "ENG",
                        "title": "Backdated import",
                        "state": "In Progress",
                        "assignee": "Thomas Baird",
                        "project": "Usage insights",
                        "cycle": "2026-W11",
                        "created_at": "2026-02-01T09:00:00.000Z",
                        "updated_at": "2026-03-20T23:00:00.000Z",
                    }
                ],
            }
        ),
    )
    after = _linear(external_services, _LINEAR_DATES_QUERY).json()["data"]

    assert added.status_code == 200, added.text
    # The new issue is older than everything the project, the cycle, Thomas and the team were dated
    # from, and newer than their updates: each keeps its creation and moves its update forward.
    newest = _shifted_iso("2026-03-20T23:00:00.000Z")
    assert _by(after["projects"]["nodes"], "name")["Usage insights"] == (
        _by(before["projects"]["nodes"], "name")["Usage insights"][0],
        newest,
    )
    assert _by(after["cycles"]["nodes"], "name")["2026-W11"] == (
        _by(before["cycles"]["nodes"], "name")["2026-W11"][0],
        newest,
    )
    assert _by(after["users"]["nodes"], "email") == _by(before["users"]["nodes"], "email")
    assert (after["teams"]["nodes"][0]["createdAt"], after["organization"]) == (
        before["teams"]["nodes"][0]["createdAt"],
        before["organization"],
    )
    # A record the update adds takes the date its file states.
    assert _by(after["issueLabels"]["nodes"], "name")["billing"] == (_shifted_iso("2025-12-01T10:00:00.000Z"),) * 2
    _assert_no_date_is_near_the_wall_clock(after)


def test_a_record_an_update_adds_takes_the_dates_its_file_states(
    external_services: RunningExternalServices,
) -> None:
    """A team keeps its stated dates though placing an issue on it advances its issue sequence, and a
    stated last update earlier than the creation is served as the creation."""
    added = _add(
        external_services,
        "linear",
        json.dumps(
            {
                "teams": [
                    {
                        "key": "OPS",
                        "name": "Operations",
                        "states": [{"name": "Todo", "type": "unstarted", "position": 1}],
                        "created_at": "2025-11-03T09:00:00.000Z",
                        "updated_at": "2026-02-14T09:00:00.000Z",
                    }
                ],
                "labels": [
                    {
                        "name": "billing",
                        "created_at": "2025-12-01T10:00:00.000Z",
                        "updated_at": "2025-11-01T10:00:00.000Z",
                    }
                ],
                "issues": [
                    {
                        "identifier": "OPS-7",
                        "team": "OPS",
                        "title": "Rotate the pager",
                        "state": "Todo",
                        "created_at": "2026-03-10T09:00:00.000Z",
                    }
                ],
            }
        ),
    )
    data = _linear(external_services, _LINEAR_DATES_QUERY).json()["data"]

    assert added.status_code == 200, added.text
    assert _by(data["teams"]["nodes"], "key")["OPS"] == (
        _shifted_iso("2025-11-03T09:00:00.000Z"),
        _shifted_iso("2026-02-14T09:00:00.000Z"),
    )
    assert _by(data["issueLabels"]["nodes"], "name")["billing"] == (_shifted_iso("2025-12-01T10:00:00.000Z"),) * 2


def test_a_project_serves_its_lead_and_dates_from_the_seed_or_its_issues(
    external_services: RunningExternalServices,
) -> None:
    added = _add(
        external_services,
        "linear",
        json.dumps(
            {
                "projects": [
                    {
                        "name": "Billing cleanup",
                        "state": "completed",
                        "description": "Invoices without drift.",
                        "lead": "thomas.baird@redwood.example",
                        "start_date": "2026-03-01",
                        "target_date": "2026-03-31",
                        "created_at": "2026-02-20T09:00:00.000Z",
                    },
                    {"name": "Legacy exports", "state": "canceled", "created_at": "2026-01-12T09:00:00.000Z"},
                    {"name": "Usage alerts", "state": "started", "created_at": "2026-02-25T09:00:00.000Z"},
                ],
                "issues": [
                    {
                        "identifier": "ENG-42",
                        "team": "ENG",
                        "title": "Alert on quota",
                        "state": "Done",
                        "project": "Usage alerts",
                        "created_at": "2026-03-05T09:00:00.000Z",
                        "updated_at": "2026-03-06T15:00:00.000Z",
                    },
                    {
                        "identifier": "ENG-40",
                        "team": "ENG",
                        "title": "Round line totals",
                        "state": "Done",
                        "project": "Billing cleanup",
                        "created_at": "2026-03-03T09:00:00.000Z",
                        "updated_at": "2026-03-18T15:00:00.000Z",
                    },
                    {
                        "identifier": "ENG-41",
                        "team": "ENG",
                        "title": "Drop the legacy rounding",
                        "state": "Done",
                        "project": "Billing cleanup",
                        "created_at": "2026-03-04T09:00:00.000Z",
                        "updated_at": "2026-03-19T15:00:00.000Z",
                    },
                ],
            }
        ),
    )
    answer = _linear(
        external_services,
        "{ projects { nodes { name description state lead { name } startDate targetDate completedAt canceledAt "
        "createdAt updatedAt progress } } "
        'team(id: "ENG") { issueCount cycles { nodes { name progress } } } }',
    )

    assert added.status_code == 200, added.text
    assert answer.status_code == 200 and "errors" not in answer.json(), answer.text
    data = answer.json()["data"]
    projects = {project.pop("name"): project for project in data["projects"]["nodes"]}
    # The seed's project states none of these: its dates are its issues', it has no lead, and one of
    # its two issues is still in progress.
    assert projects["Usage insights"] == {
        "description": "",
        "state": "started",
        "lead": None,
        "startDate": _shifted_iso("2026-03-02T09:00:00.000Z")[:10],
        "targetDate": _shifted_iso("2026-03-13T00:00:00.000Z")[:10],
        "completedAt": None,
        "canceledAt": None,
        "createdAt": _shifted_iso("2026-03-02T09:00:00.000Z"),
        "updatedAt": _shifted_iso("2026-03-20T12:00:00.000Z"),
        "progress": 0.5,
    }
    assert projects["Billing cleanup"] == {
        "description": "Invoices without drift.",
        "state": "completed",
        "lead": {"name": "Thomas Baird"},
        "startDate": _shifted_iso("2026-03-01T00:00:00.000Z")[:10],
        "targetDate": _shifted_iso("2026-03-31T00:00:00.000Z")[:10],
        "completedAt": _shifted_iso("2026-03-19T15:00:00.000Z"),
        "canceledAt": None,
        "createdAt": _shifted_iso("2026-02-20T09:00:00.000Z"),
        "updatedAt": _shifted_iso("2026-03-19T15:00:00.000Z"),
        "progress": 1,
    }
    # A project has a completedAt or canceledAt only in that state, whatever its issues are.
    assert (projects["Usage alerts"]["completedAt"], projects["Usage alerts"]["canceledAt"]) == (None, None)
    assert (projects["Legacy exports"]["completedAt"], projects["Legacy exports"]["canceledAt"]) == (
        None,
        projects["Legacy exports"]["updatedAt"],
    )
    assert projects["Legacy exports"]["updatedAt"] == _shifted_iso("2026-01-12T09:00:00.000Z")
    assert data["team"] == {"issueCount": 5, "cycles": {"nodes": [{"name": "2026-W11", "progress": 1}]}}
    assert _control(external_services, "health")["unsupported_calls"] == {}


def test_every_slack_date_is_the_seeds_or_derived_from_its_messages(
    external_services: RunningExternalServices,
) -> None:
    added = _add(
        external_services,
        "slack",
        json.dumps(
            {
                "users": [
                    {"name": "olivia_chen", "real_name": "Olivia Chen"},
                    {"name": "sam", "real_name": "Sam Ito", "created": "2026-02-10T08:00:00.000Z"},
                ],
                "channels": [
                    {"name": "planning", "created": "2026-02-02T09:30:00.000Z"},
                    {"name": "quiet", "members": ["sam"]},
                ],
                "messages": [
                    {"channel": "planning", "user": "olivia_chen", "ts": "1774050000.000000", "text": "Q2 draft."},
                ],
            }
        ),
    )
    channels = {
        channel["name"]: channel
        for channel in _slack(external_services, "conversations.list", types="public_channel,private_channel")[
            "channels"
        ]
    }
    users = {member["name"]: member for member in _slack(external_services, "users.list")["members"]}

    assert added.status_code == 200, added.text
    # A channel is created at its first message unless its file says otherwise, and one with no
    # message at the earliest message of all; its topic and purpose were set when it was created.
    planning_created = int(datetime.fromisoformat("2026-02-02T09:30:00+00:00").timestamp())
    expected_created = {
        "announcements": _shifted_seconds("1769123456.000000"),
        "eng-oncall": _shifted_seconds("1773900000.000000"),
        "planning": planning_created + EXTERNAL_SERVICES_TEST_SHIFT_SECONDS,
        "quiet": _shifted_seconds("1769123456.000000"),
    }
    assert {name: channel["created"] for name, channel in channels.items()} == expected_created
    assert {name: channel["topic"]["last_set"] for name, channel in channels.items()} == expected_created
    assert {name: channel["purpose"]["last_set"] for name, channel in channels.items()} == expected_created
    # A user was last updated at their first message unless their file says otherwise, and one
    # without a message at the earliest message of all.
    sam_created = int(datetime.fromisoformat("2026-02-10T08:00:00+00:00").timestamp())
    assert {name: user["updated"] for name, user in users.items()} == {
        "claire": _shifted_seconds("1769123456.000000"),
        "pagerbot": _shifted_seconds("1773900000.000000"),
        "morgan.reyes": _shifted_seconds("1774000000.000000"),
        "olivia_chen": _shifted_seconds("1774050000.000000"),
        "sam": sam_created + EXTERNAL_SERVICES_TEST_SHIFT_SECONDS,
    }
    info = _slack(external_services, "users.info", user=users["claire"]["id"])
    assert info["user"]["updated"] == _shifted_seconds("1769123456.000000")
    _assert_no_date_is_near_the_wall_clock(channels, users)


def test_a_shift_to_the_trials_start_is_a_whole_number_of_days(
    external_services_started_mid_day: RunningExternalServices,
) -> None:
    """The launcher is told it started part of a day past a whole number of days after the anchor,
    and drops that part, so every timestamp keeps its weekday and its time of day."""
    services = external_services_started_mid_day
    issue = _linear(services, '{ issue(id: "ENG-2") { createdAt } }')
    history = _slack(services, "conversations.history", channel=_channel_id(services, "eng-oncall"))

    assert _control(services, "health")["shift_ms"] == EXTERNAL_SERVICES_TEST_SHIFT_SECONDS * 1000
    assert issue.json()["data"]["issue"]["createdAt"] == _shifted_iso("2026-03-19T09:00:00.000Z")
    assert history["messages"][0]["ts"] == _shifted("1774000000.000000")


def test_history_takes_oldest_and_latest(external_services: RunningExternalServices) -> None:
    channel_id = _channel_id(external_services, "eng-oncall")
    boundary = _shifted("1773900000.000000")

    newer = _slack(external_services, "conversations.history", channel=channel_id, oldest=boundary)
    inclusive = _slack(
        external_services, "conversations.history", channel=channel_id, oldest=boundary, inclusive="true"
    )
    older = _slack(
        external_services, "conversations.history", channel=channel_id, latest=_shifted("1774000000.000000")
    )

    assert [message["ts"] for message in newer["messages"]] == [_shifted("1774000000.000000")]
    assert len(inclusive["messages"]) == 2
    assert [message["ts"] for message in older["messages"]] == [boundary]
    first_page = _slack(
        external_services, "conversations.history", channel=channel_id, oldest=boundary, inclusive="true", limit="1"
    )
    second_page = _slack(
        external_services,
        "conversations.history",
        channel=channel_id,
        oldest=boundary,
        inclusive="true",
        limit="1",
        cursor=first_page["response_metadata"]["next_cursor"],
    )
    stale = _slack(external_services, "conversations.history", channel=channel_id, oldest=boundary, cursor="1.000000")
    assert [message["ts"] for message in first_page["messages"] + second_page["messages"]] == [
        _shifted("1774000000.000000"),
        boundary,
    ]
    assert (second_page["has_more"], stale) == (False, {"ok": False, "error": "invalid_cursor"})


def test_search_finds_messages_by_text_and_channel(external_services: RunningExternalServices) -> None:
    found = _slack(external_services, "search.messages", query="latency in:#eng-oncall")

    assert found["messages"]["total"] == 2
    assert {match["channel"]["name"] for match in found["messages"]["matches"]} == {"eng-oncall"}
    assert _slack(external_services, "search.messages", query="latency in:#announcements")["messages"]["total"] == 0


def test_search_answers_datalibs_reply_search_query(external_services: RunningExternalServices) -> None:
    """The query datalib's reply search sends: `is:thread`, the channel as `in:<#id>`, whole-day bounds
    two days past each end of the stretch it searches, and a page sorted by timestamp. It reads a
    reply's thread off the permalink's `thread_ts`, and tells a reply from a parent by that value
    differing from the match's own `ts`."""
    channel_id = _channel_id(external_services, "eng-oncall")
    root_ts = _shifted("1773900000.000000")
    reply_ts = _shifted("1773900600.000000")
    root_day = datetime.fromtimestamp(int(root_ts.split(".")[0]), tz=UTC).date()
    query = "is:thread in:<#{}> after:{} before:{}".format(
        channel_id, root_day - timedelta(days=2), root_day + timedelta(days=2)
    )
    found = _slack(
        external_services, "search.messages", query=query, sort="timestamp", sort_dir="desc", count="100", page="1"
    )

    reply, root = found["messages"]["matches"]
    assert (reply["ts"], root["ts"]) == (reply_ts, root_ts)
    assert reply["permalink"].endswith("/p{}?thread_ts={}".format(reply_ts.replace(".", ""), root_ts))
    assert root["permalink"].endswith("/p{}?thread_ts={}".format(root_ts.replace(".", ""), root_ts))
    # Several in: filters are alternatives, as Slack reads them: datalib names every channel of a
    # workspace in one query, and a thread in any of them is found.
    announcements_id = _channel_id(external_services, "announcements")
    both = _slack(
        external_services,
        "search.messages",
        query="is:thread in:<#{}> in:<#{}> after:{} before:{}".format(
            channel_id, announcements_id, root_day - timedelta(days=2), root_day + timedelta(days=2)
        ),
        sort="timestamp",
        sort_dir="desc",
        count="100",
        page="1",
    )
    assert {match["ts"] for match in both["messages"]["matches"]} >= {reply_ts, root_ts}
    assert {match["channel"]["id"] for match in both["messages"]["matches"]} >= {channel_id}
    in_either = _search(external_services, "in:#eng-oncall in:#announcements")
    in_each = _search(external_services, "in:#eng-oncall") + _search(external_services, "in:#announcements")
    assert sorted(in_either) == sorted(in_each)
    assert in_either == sorted(in_either, key=float, reverse=True)
    # The `<#id|name>` form names the channel as the `#name` form does, and nothing in the query is a
    # gap the fake counts.
    assert _search(external_services, "in:<#{}|eng-oncall>".format(channel_id)) == _search(
        external_services, "in:#eng-oncall"
    )
    assert _control(external_services, "health")["unsupported_calls"] == {}


def test_an_update_posted_without_a_step_takes_absolute_timestamps_only(
    external_services: RunningExternalServices,
) -> None:
    """Nothing is taken to follow a step it does not name: a relative timestamp in an update posted
    without `?after=` is refused, nothing is recorded under step_ends, and the same file posted naming
    a step is taken."""
    update = {
        "users": [],
        "channels": [],
        "messages": [{"channel": "eng-oncall", "user": "morgan.reyes", "ts": "mirror+00:00:00", "text": "Paging."}],
    }
    before = _control(external_services, "health")["counts"]

    refused = _add(external_services, "slack", json.dumps(update))
    taken = _add_after(external_services, "slack", "mirror", update)

    assert refused.status_code == 400
    assert refused.json()["error"] == (
        "mirror+00:00:00 is a relative timestamp, which counts from the end of the step an update follows; "
        "this update follows none (POST ...?after=<step>)"
    )
    assert _control(external_services, "health")["counts"]["slack"]["messages"] == before["slack"]["messages"] + 1
    assert taken.json()["after"] == "mirror"
    assert list(_control(external_services, "health")["step_ends"]) == ["mirror"]
    # An absolute update posted without a step is taken as before, follows no step and records none.
    absolute = _add(
        external_services, "slack", external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "slack")
    )
    assert (absolute.json()["ok"], absolute.json()["after"], absolute.json()["after_last_request_at"]) == (
        True,
        None,
        None,
    )
    assert list(_control(external_services, "health")["step_ends"]) == ["mirror"]


def test_a_relative_timestamp_counts_from_the_last_request_the_fake_served(
    external_services: RunningExternalServices,
) -> None:
    """An update's own instants written as `<step>+HH:MM:SS` land that long after the last request any fake
    served while that step ran, whatever the shift; a reply's `thread_ts` stays the seed's absolute ts
    and resolves under the shift to the root the seed placed."""
    channel_id = _channel_id(external_services, "eng-oncall")
    before = _control(external_services, "health")
    # Offsets of zero, told apart by the fraction: the instants land on the step's end itself, which is
    # already past, so the test spends no wall-clock time waiting for them to come round.
    update = {
        "users": [],
        "channels": [],
        "messages": [
            {"channel": "eng-oncall", "user": "morgan.reyes", "ts": "mirror+00:00:00", "text": "Paging the on-call."},
            {
                "channel": "eng-oncall",
                "user": "morgan.reyes",
                "ts": "mirror+00:00:00.000001",
                "thread_ts": "1773900000.000000",
                "text": "Rolled back.",
            },
        ],
    }

    added = _add_after(external_services, "slack", "mirror", update)

    assert added.status_code == 200, added.text
    health = _control(external_services, "health")
    assert (before["step_ends"], before["start_at"]) == ({}, _shifted_iso("2026-03-21T00:00:00.000Z"))
    # The step ended with the conversations.list request above, the latest the fake had served; the
    # health requests in between are control calls and count for nothing.
    assert health["step_ends"]["mirror"]["last_request_at"] == before["last_request_at"]
    assert added.json()["after_last_request_at"] == before["last_request_at"]
    end_seconds = int(_instant(health["step_ends"]["mirror"]["last_request_at"]).timestamp())
    root_ts, reply_ts = "{}.000000".format(end_seconds), "{}.000001".format(end_seconds)
    history = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    assert history[0]["ts"] == root_ts
    replies = _slack(external_services, "conversations.replies", channel=channel_id, ts=_shifted("1773900000.000000"))
    assert [message["ts"] for message in replies["messages"]][-1] == reply_ts
    # The seed's root now names the new reply as its latest_reply, in history and as the thread's
    # parent copy: what a downloader compares to know the thread it holds has grown.
    seed_root = next(message for message in history if message["ts"] == _shifted("1773900000.000000"))
    assert (seed_root["reply_count"], seed_root["latest_reply"]) == (2, reply_ts)
    assert replies["messages"][0]["latest_reply"] == reply_ts
    assert "latest_reply" not in history[0]
    # A second file following the same step counts from the same end, after more requests have been served.
    second = _add_after(
        external_services,
        "slack",
        "mirror",
        {
            "messages": [
                {
                    "channel": "announcements",
                    "user": "claire",
                    "ts": "mirror+00:00:00.000002",
                    "text": "Status page updated.",
                }
            ]
        },
    )
    assert second.status_code == 200, second.text
    assert second.json()["after_last_request_at"] == before["last_request_at"]
    announcements = _slack(
        external_services, "conversations.history", channel=_channel_id(external_services, "announcements")
    )
    assert announcements["messages"][0]["ts"] == "{}.000002".format(end_seconds)


def test_an_update_whose_instants_are_still_in_the_future_is_refused_with_a_wait(
    external_services: RunningExternalServices,
) -> None:
    before = _control(external_services, "health")["counts"]
    update = {
        "messages": [{"channel": "eng-oncall", "user": "morgan.reyes", "ts": "mirror+01:00:00", "text": "Later."}]
    }

    answer = _add_after(external_services, "slack", "mirror", update)

    assert answer.status_code == 409, answer.text
    body = answer.json()
    assert body["ok"] is False and 3590 <= body["retry_after_seconds"] <= 3600
    health = _control(external_services, "health")
    assert (health["step_ends"], health["counts"]) == ({}, before)


def test_a_relative_timestamp_may_count_from_the_end_of_an_earlier_step(
    external_services: RunningExternalServices,
) -> None:
    """A later update names an earlier step to refer to a record the update after that step added;
    naming a step no update has followed is refused."""
    first = _add_after(
        external_services,
        "slack",
        "mirror",
        {
            "messages": [
                {"channel": "eng-oncall", "user": "morgan.reyes", "ts": "mirror+00:00:00", "text": "Opening a thread."}
            ]
        },
    )
    # One request served between the two updates, so the triage step ends no earlier than mirror did.
    _channel_id(external_services, "eng-oncall")
    second = _add_after(
        external_services,
        "slack",
        "triage",
        {
            "messages": [
                {
                    "channel": "eng-oncall",
                    "user": "claire",
                    "ts": "triage+00:00:00.000001",
                    "thread_ts": "mirror+00:00:00",
                    "text": "Replying in it.",
                }
            ]
        },
    )
    unknown = _add_after(
        external_services,
        "slack",
        "followup",
        {
            "messages": [
                {
                    "channel": "eng-oncall",
                    "user": "claire",
                    "ts": "followup+00:00:00",
                    "thread_ts": "nosuch+00:00:00",
                    "text": "?",
                }
            ]
        },
    )

    assert (first.status_code, second.status_code) == (200, 200), second.text
    ends = _control(external_services, "health")["step_ends"]
    assert _instant(ends["triage"]["last_request_at"]) >= _instant(ends["mirror"]["last_request_at"])
    root_ts = "{}.000000".format(int(_instant(ends["mirror"]["last_request_at"]).timestamp()))
    replies = _slack(
        external_services, "conversations.replies", channel=_channel_id(external_services, "eng-oncall"), ts=root_ts
    )
    assert [message["text"] for message in replies["messages"]] == ["Opening a thread.", "Replying in it."]
    assert unknown.status_code == 400 and "nosuch" in unknown.json()["error"]


def test_a_gmail_message_may_be_dated_relatively_with_its_offset_stated_apart(
    external_services: RunningExternalServices,
) -> None:
    """An update's message dated `<step>+HH:MM:SS` lands that long after the step's last request, as a
    Slack message does, and is history newer than the seed's; a relative instant carries no offset, so
    `date_offset` states the Date header's, UTC when none is given, and an absolutely dated message may
    not carry one."""
    before = _gmail(external_services, "me/profile")
    update = {
        "messages": [
            {**_PLACEABLE_EMAIL, "key": "relative-pacific", "date": "mirror+00:00:00", "date_offset": "-07:00"},
            {
                **_PLACEABLE_EMAIL,
                "key": "relative-utc",
                "date": "mirror+00:00:00.000001",
                "in_reply_to": "invoice-followup",
            },
        ]
    }

    added = _add_after(external_services, "google", "mirror", update)
    refused = _add_after(
        external_services, "google", "mirror", {"messages": [{**_PLACEABLE_EMAIL, "key": "twice", "date_offset": "Z"}]}
    )

    assert added.status_code == 200, added.text
    ended = _instant(_control(external_services, "health")["step_ends"]["mirror"]["last_request_at"])
    keys = _message_keys(external_services)
    pacific = _gmail(external_services, "me/messages/{}".format(keys["relative-pacific"]))
    utc = _gmail(external_services, "me/messages/{}".format(keys["relative-utc"]))
    # A microsecond of fraction is below the millisecond the fake keeps, so both land on the end itself.
    assert pacific["internalDate"] == utc["internalDate"] == str(round(ended.timestamp() * 1000))
    assert _headers(pacific)["Date"] == _date_header(ended.astimezone(timezone(timedelta(hours=-7))))
    assert _headers(utc)["Date"] == _date_header(ended)
    assert utc["threadId"] == keys["invoice-question"]
    history = _gmail(external_services, "me/history", startHistoryId=before["historyId"])
    assert [entry["message"]["id"] for record in history["history"] for entry in record["messagesAdded"]] == [
        keys["relative-pacific"],
        keys["relative-utc"],
    ]
    assert refused.status_code == 400 and "date_offset beside an absolute date" in refused.json()["error"]


def test_the_build_check_and_the_fake_gmail_refuse_the_same_date_offsets(
    external_services: RunningExternalServices,
) -> None:
    """A relatively dated message's `date_offset` is checked twice, at build and by the fake, and the
    two agree on every value: an offset a real zone could have is taken by both, and one outside it
    (or not an offset at all) is refused by both in the same words, before the fake would serve a Date
    header with a malformed zone."""
    service = service_named("google")
    known = parse_service_seed(
        service, external_services_fixture_text(EXTERNAL_SERVICES_SEED_FIXTURE, "google"), "seed"
    ).known
    refusal = "is not Z or a UTC offset such as +01:00 with hours up to 14 and minutes under 60"

    for index, (offset, is_real) in enumerate(
        (
            ("Z", True),
            ("+14:00", True),
            ("-12:00", True),
            ("+05:45", True),
            ("+15:00", False),
            ("-03:60", False),
            ("+99:99", False),
            ("PST", False),
        )
    ):
        update = {
            "messages": [
                {
                    **_PLACEABLE_EMAIL,
                    "key": "offset-{}".format(index),
                    "date": "mirror+00:00:00",
                    "date_offset": offset,
                }
            ]
        }
        added = _add_after(external_services, "google", "mirror", update)
        if is_real:
            parse_service_update(service, json.dumps(update), known, "update", "mirror")
            assert added.status_code == 200, (offset, added.text)
        else:
            with pytest.raises(TaskAuthoringError, match=re.escape(refusal)):
                parse_service_update(service, json.dumps(update), known, "update", "mirror")
            assert added.status_code == 400 and refusal in added.json()["error"], (offset, added.text)


def test_a_comment_moves_its_issues_updated_at_forward(external_services: RunningExternalServices) -> None:
    """A comment is activity on its issue, as on Linear: the issue's updatedAt moves to the comment's
    creation when that is later, which is how a downloader walking issues by updatedAt meets the
    issue again, and stays where it was for a comment dated before it."""
    update = {
        "comments": [
            {"issue": "ENG-1", "user": "Thomas Baird", "body": "Reopening this.", "created_at": "mirror+00:00:00"},
            {
                "issue": "ENG-2",
                "user": "Thomas Baird",
                "body": "An older note.",
                "created_at": "2026-03-19T10:00:00.000Z",
            },
        ]
    }

    added = _add_after(external_services, "linear", "mirror", update)

    assert added.status_code == 200, added.text
    ended = _control(external_services, "health")["step_ends"]["mirror"]["last_request_at"]
    issues = _linear(external_services, "{ issues(orderBy: updatedAt) { nodes { identifier updatedAt } } }")
    assert [(issue["identifier"], issue["updatedAt"]) for issue in issues.json()["data"]["issues"]["nodes"]] == [
        ("ENG-1", ended),
        ("ENG-2", _shifted_iso("2026-03-20T12:00:00.000Z")),
    ]


def test_client_counts_names_each_channels_newest_message_and_its_last_change(
    external_services: RunningExternalServices,
) -> None:
    """The unpublished sidebar method a downloader skips quiet channels by: `latest` is the channel's
    newest top-level message, `updated` moves with a reply or an edit as well, and the fake serves it
    rather than counting it as a gap."""
    channel_id = _channel_id(external_services, "eng-oncall")
    before = _slack_post(external_services, "client.counts")
    row = next(entry for entry in before["channels"] if entry["id"] == channel_id)
    history = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    newest_root = max((m["ts"] for m in history), key=float)
    assert (row["latest"], row["last_read"]) == (newest_root, newest_root)
    assert float(row["updated"]) >= float(newest_root)
    # One row per conversation the token's user is in, as the sidebar shows them.
    mine = _slack(external_services, "users.conversations", types="public_channel,private_channel")["channels"]
    assert {entry["id"] for entry in before["channels"]} == {channel["id"] for channel in mine} >= {channel_id}
    assert before["threads"] == {"has_unreads": False, "mention_count": 0}

    # An edit of a seed root moves updated and leaves latest; a new root moves both.
    edited = _add_after(
        external_services,
        "slack",
        "mirror",
        {
            "messages": [
                {
                    "channel": "eng-oncall",
                    "user": "claire",
                    "ts": "1773900000.000000",
                    "edited_ts": "mirror+00:00:00",
                    "text": "ALERT resolved",
                }
            ]
        },
    )
    assert edited.status_code == 200, edited.text
    after_edit = next(e for e in _slack_post(external_services, "client.counts")["channels"] if e["id"] == channel_id)
    assert after_edit["latest"] == newest_root and float(after_edit["updated"]) > float(row["updated"])
    added = _add_after(
        external_services,
        "slack",
        "mirror",
        {"messages": [{"channel": "eng-oncall", "user": "claire", "ts": "mirror+00:00:00.000001", "text": "New"}]},
    )
    assert added.status_code == 200, added.text
    after_root = next(e for e in _slack_post(external_services, "client.counts")["channels"] if e["id"] == channel_id)
    assert float(after_root["latest"]) > float(newest_root) and after_root["updated"] == after_root["latest"]
    assert "slack:client.counts" not in _control(external_services, "health")["unsupported_calls"]


def test_an_update_edits_a_message_it_names_with_edited_ts_and_refuses_a_bare_repeat(
    external_services: RunningExternalServices,
) -> None:
    channel_id = _channel_id(external_services, "eng-oncall")
    root = "1773900000.000000"
    edit = {
        "messages": [
            {
                "channel": "eng-oncall",
                "user": "claire",
                "ts": root,
                "edited_ts": "mirror+00:00:00",
                "text": "ALERT resolved: gateway p99 back under threshold",
            }
        ]
    }

    added = _add_after(external_services, "slack", "mirror", edit)
    repeat = _add_after(
        external_services,
        "slack",
        "mirror",
        {"messages": [{"channel": "eng-oncall", "user": "claire", "ts": root, "text": "again"}]},
    )
    unknown = _add_after(
        external_services,
        "slack",
        "mirror",
        {
            "messages": [
                {
                    "channel": "eng-oncall",
                    "user": "claire",
                    "ts": "1700000000.000000",
                    "edited_ts": "mirror+00:00:00",
                    "text": "?",
                }
            ]
        },
    )

    assert added.status_code == 200, added.text
    assert added.json()["added"] == {**_NO_SLACK_CHANGES, "slack_edits": 1}
    ended = _control(external_services, "health")["step_ends"]["mirror"]["last_request_at"]
    history = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    message = next(m for m in history if m["ts"] == _shifted(root))
    assert message["text"] == "ALERT resolved: gateway p99 back under threshold"
    assert message["edited"] == {
        "user": _user_ids(external_services)["claire"],
        "ts": "{}.000000".format(int(_instant(ended).timestamp())),
    }
    # The edit changed the text and nothing of the thread.
    assert (message["reply_count"], message["thread_ts"], message["latest_reply"]) == (
        1,
        _shifted(root),
        _shifted("1773900600.000000"),
    )
    assert repeat.status_code == 400 and "edited_ts" in repeat.json()["error"]
    assert unknown.status_code == 400 and "no such message" in unknown.json()["error"]
    unchanged = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    assert next(m for m in unchanged if m["ts"] == _shifted(root))["text"] == message["text"]


def _checked(
    services: RunningExternalServices, known: KnownRecords, after: str, update: dict[str, Any]
) -> KnownRecords:
    """Post a Slack update the checks accept, naming the step it follows, and return what the checks
    say the fake holds afterwards: the checks promise that a file they accept is one the launcher takes."""
    held = parse_service_update(service_named("slack"), json.dumps(update), known, "update", after)
    added = _add_after(services, "slack", after, update)
    assert added.status_code == 200, added.text
    return held


def _refused(services: RunningExternalServices, known: KnownRecords, after: str, update: dict[str, Any]) -> str:
    """Post a Slack update the checks refuse, and return the launcher's refusal, which agrees."""
    with pytest.raises(TaskAuthoringError):
        parse_service_update(service_named("slack"), json.dumps(update), known, "update", after)
    refused = _add_after(services, "slack", after, update)
    assert refused.status_code == 400, refused.text
    return refused.json()["error"]


def _slack_seed_known() -> KnownRecords:
    return parse_service_seed(
        service_named("slack"), external_services_fixture_text(EXTERNAL_SERVICES_SEED_FIXTURE, "slack"), "seed"
    ).known


def _counts_row(services: RunningExternalServices, channel_id: str) -> dict[str, Any] | None:
    return next((row for row in _slack_post(services, "client.counts")["channels"] if row["id"] == channel_id), None)


def test_an_update_deletes_a_message_it_names_with_deleted_ts(external_services: RunningExternalServices) -> None:
    """A deleted reply leaves its thread and its parent's counts follow; a deleted top-level message
    with no replies is gone; one with replies is left as Slack leaves it, a tombstone heading the
    thread; and client.counts moves the channel's `updated` for each, which is how a downloader that
    reads the sidebar's counts is told the channel changed."""
    channel_id = _channel_id(external_services, "eng-oncall")
    root, reply, lone = "1773900000.000000", "1773900600.000000", "1774000000.000000"
    before = _counts_row(external_services, channel_id)
    assert before is not None
    held_before = _control(external_services, "health")["counts"]["slack"]["messages"]
    known = _slack_seed_known()

    known = _checked(
        external_services,
        known,
        "mirror",
        {"messages": [{"channel": "eng-oncall", "ts": reply, "deleted_ts": "mirror+00:00:00"}]},
    )

    history = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    parent = next(m for m in history if m["ts"] == _shifted(root))
    assert not {"reply_count", "reply_users", "thread_ts", "latest_reply"} & set(parent)
    assert [
        m["ts"]
        for m in _slack(external_services, "conversations.replies", channel=channel_id, ts=_shifted(root))["messages"]
    ] == [_shifted(root)]
    after_reply = _counts_row(external_services, channel_id)
    assert after_reply is not None
    assert after_reply["latest"] == before["latest"] and float(after_reply["updated"]) > float(before["updated"])

    # A reply makes the lone root a thread's parent, and deleting the parent leaves a tombstone.
    known = _checked(
        external_services,
        known,
        "mirror",
        {
            "messages": [
                {
                    "channel": "eng-oncall",
                    "user": "claire",
                    "ts": "mirror+00:00:00.000001",
                    "thread_ts": lone,
                    "text": "Yes, in ENG-2.",
                }
            ]
        },
    )
    known = _checked(
        external_services,
        known,
        "mirror",
        {"messages": [{"channel": "eng-oncall", "ts": lone, "deleted_ts": "mirror+00:00:00.000002"}]},
    )
    tombstone = next(
        m
        for m in _slack(external_services, "conversations.history", channel=channel_id)["messages"]
        if m["ts"] == _shifted(lone)
    )
    assert (tombstone["subtype"], tombstone["text"], tombstone["user"]) == (
        "tombstone",
        "This message was deleted.",
        "USLACKBOT",
    )
    assert (tombstone["reply_count"], tombstone["thread_ts"]) == (1, _shifted(lone))
    thread = _slack(external_services, "conversations.replies", channel=channel_id, ts=_shifted(lone))["messages"]
    assert [m.get("subtype") for m in thread] == ["tombstone", None]
    # The placeholder is no one's words: search never matches it, and nobody is a member for it.
    assert _search(external_services, "tracked") == [] and _search(external_services, "deleted") == []
    assert "USLACKBOT" not in _members(external_services, "eng-oncall")

    # A top-level message with no replies is gone.
    known = _checked(
        external_services,
        known,
        "mirror",
        {
            "messages": [
                {"channel": "announcements", "ts": "1769123456.000000", "deleted_ts": "mirror+00:00:00.000003"}
            ]
        },
    )
    assert (
        _slack(external_services, "conversations.history", channel=_channel_id(external_services, "announcements"))[
            "messages"
        ]
        == []
    )
    assert _control(external_services, "health")["counts"]["slack"]["messages"] == held_before - 2 + 1

    # The checks and the launcher refuse the same deletions, and a refused one changes nothing.
    assert "deleted already" in _refused(
        external_services,
        known,
        "mirror",
        {"messages": [{"channel": "eng-oncall", "ts": lone, "deleted_ts": "mirror+00:00:00.000004"}]},
    )
    assert "no such message" in _refused(
        external_services,
        known,
        "mirror",
        {
            "messages": [
                {"channel": "announcements", "ts": "1769123456.000000", "deleted_ts": "mirror+00:00:00.000004"}
            ]
        },
    )
    assert "deleted_ts alone" in _refused(
        external_services,
        known,
        "mirror",
        {"messages": [{"channel": "eng-oncall", "ts": root, "deleted_ts": "mirror+00:00:00.000004", "text": "gone"}]},
    )
    assert "no later than it was posted" in _refused(
        external_services, known, "mirror", {"messages": [{"channel": "eng-oncall", "ts": root, "deleted_ts": root}]}
    )
    assert "not edited" in _refused(
        external_services,
        known,
        "mirror",
        {
            "messages": [
                {
                    "channel": "eng-oncall",
                    "user": "claire",
                    "ts": lone,
                    "edited_ts": "mirror+00:00:00.000004",
                    "text": "back",
                }
            ]
        },
    )
    assert _control(external_services, "health")["counts"]["slack"]["messages"] == held_before - 2 + 1


def test_a_tombstone_is_gone_once_its_last_reply_is_deleted(external_services: RunningExternalServices) -> None:
    """A deleted parent with two replies is left as a tombstone; deleting both replies removes it, so
    its ts answers conversations.history and conversations.replies as a ts that never held a message."""
    channel_id = _channel_id(external_services, "eng-oncall")
    root, reply = "1773900000.000000", "1773900600.000000"
    known = _checked(
        external_services,
        _slack_seed_known(),
        "mirror",
        {
            "messages": [
                {
                    "channel": "eng-oncall",
                    "user": "claire",
                    "ts": "mirror+00:00:00",
                    "thread_ts": root,
                    "text": "A second reply.",
                },
                {"channel": "eng-oncall", "ts": root, "deleted_ts": "mirror+00:00:00.000001"},
            ]
        },
    )
    history = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    assert next(m for m in history if m["ts"] == _shifted(root))["subtype"] == "tombstone"

    _checked(
        external_services,
        known,
        "mirror",
        {
            "messages": [
                {"channel": "eng-oncall", "ts": reply, "deleted_ts": "mirror+00:00:00.000002"},
                {"channel": "eng-oncall", "ts": "mirror+00:00:00", "deleted_ts": "mirror+00:00:00.000003"},
            ]
        },
    )

    history = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    assert _shifted(root) not in {m["ts"] for m in history}
    assert _slack(external_services, "conversations.replies", channel=channel_id, ts=_shifted(root)) == _slack(
        external_services, "conversations.replies", channel=channel_id, ts="1700000000.000000"
    )


def test_an_update_renames_a_channel_which_keeps_its_id_under_its_new_name(
    external_services: RunningExternalServices,
) -> None:
    """A rename keeps the channel's id, lists it under the new name alone, posts Slack's channel_name
    message, and from then on the file names the channel by its new name; the old name is free for
    a new channel."""
    channel_id = _channel_id(external_services, "eng-oncall")
    creator = _slack(external_services, "conversations.info", channel=channel_id)["channel"]["creator"]
    known = _slack_seed_known()

    known = _checked(
        external_services,
        known,
        "mirror",
        {
            "channels": [{"name": "eng-oncall", "renamed_to": "oncall", "renamed_ts": "mirror+00:00:00"}],
            "messages": [
                {
                    "channel": "oncall",
                    "user": "claire",
                    "ts": "mirror+00:00:00.000001",
                    "text": "Shorter name, same channel.",
                }
            ],
        },
    )

    listed = {ch["name"]: ch["id"] for ch in _slack(external_services, "conversations.list")["channels"]}
    assert listed["oncall"] == channel_id and "eng-oncall" not in listed
    assert _slack(external_services, "conversations.info", channel=channel_id)["channel"]["name"] == "oncall"
    history = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    notice = next(m for m in history if m.get("subtype") == "channel_name")
    assert (notice["old_name"], notice["name"], notice["user"]) == ("eng-oncall", "oncall", creator)
    assert notice["text"] == '<@{}> has renamed the channel from "eng-oncall" to "oncall"'.format(creator)
    ended = _control(external_services, "health")["step_ends"]["mirror"]["last_request_at"]
    assert notice["ts"] == "{}.000000".format(int(_instant(ended).timestamp()))
    assert _search(external_services, "shorter in:#oncall") == ["{}.000001".format(int(_instant(ended).timestamp()))]
    # A later file lists the channel by its new name, and its id stays; a message under the old name
    # names no channel, and an edit of a held message is made under the new name.
    known = _checked(
        external_services, known, "mirror", {"channels": [{"name": "oncall", "members": ["morgan.reyes"]}]}
    )
    assert _slack(external_services, "conversations.info", channel=channel_id)["channel"]["id"] == channel_id
    known = _checked(
        external_services,
        known,
        "mirror",
        {
            "messages": [
                {
                    "channel": "oncall",
                    "user": "claire",
                    "ts": "1773900000.000000",
                    "edited_ts": "mirror+00:00:00.000002",
                    "text": "ALERT resolved",
                }
            ]
        },
    )
    assert "unknown channel" in _refused(
        external_services,
        known,
        "mirror",
        {"messages": [{"channel": "eng-oncall", "user": "claire", "ts": "mirror+00:00:00.000003", "text": "Lost."}]},
    )
    assert "never changes" in _refused(
        external_services, known, "mirror", {"channels": [{"name": "oncall", "id": "C0000000001"}]}
    )
    assert "names a conversation the fake holds" in _refused(
        external_services,
        known,
        "mirror",
        {"channels": [{"name": "oncall", "renamed_to": "announcements", "renamed_ts": "mirror+00:00:00.000003"}]},
    )
    assert "together" in _refused(
        external_services, known, "mirror", {"channels": [{"name": "oncall", "renamed_to": "on-call"}]}
    )
    # The old name is free, but the channel kept the id derived from it, so a new channel states one.
    assert "takes the id" in _refused(external_services, known, "mirror", {"channels": [{"name": "eng-oncall"}]})
    known = _checked(
        external_services,
        known,
        "mirror",
        {
            "channels": [{"name": "eng-oncall", "id": "C0NEWONCALL"}],
            "messages": [
                {
                    "channel": "eng-oncall",
                    "user": "claire",
                    "ts": "mirror+00:00:00.000003",
                    "text": "A new channel under the old name.",
                }
            ],
        },
    )
    assert _channel_id(external_services, "eng-oncall") == "C0NEWONCALL" != channel_id
    assert known.holds("channels", "oncall") and known.holds("channels", "eng-oncall")


def test_an_update_archives_a_channel_which_still_answers_history_and_takes_no_message(
    external_services: RunningExternalServices,
) -> None:
    """An archived channel is left out of a listing that excludes archived channels, still answers
    conversations.history and conversations.replies with Slack's channel_archive message last, has no
    row in client.counts, and takes nothing more."""
    channel_id = _channel_id(external_services, "eng-oncall")
    known = _slack_seed_known()
    assert "no later than its last message" in _refused(
        external_services, known, "mirror", {"channels": [{"name": "eng-oncall", "archived_ts": "1773900000.000000"}]}
    )

    known = _checked(
        external_services, known, "mirror", {"channels": [{"name": "eng-oncall", "archived_ts": "mirror+00:00:00"}]}
    )

    assert "eng-oncall" not in [
        ch["name"] for ch in _slack(external_services, "conversations.list", exclude_archived="true")["channels"]
    ]
    listed = next(ch for ch in _slack(external_services, "conversations.list")["channels"] if ch["id"] == channel_id)
    assert listed["is_archived"] is True
    assert channel_id in [ch["id"] for ch in _slack(external_services, "users.conversations")["channels"]]
    assert channel_id not in [
        ch["id"] for ch in _slack(external_services, "users.conversations", exclude_archived="true")["channels"]
    ]
    history = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    assert [m.get("subtype") for m in history] == ["channel_archive", None, None]
    assert history[0]["text"].endswith("has archived the channel")
    assert (
        len(
            _slack(external_services, "conversations.replies", channel=channel_id, ts=_shifted("1773900000.000000"))[
                "messages"
            ]
        )
        == 2
    )
    assert _counts_row(external_services, channel_id) is None
    before = _control(external_services, "health")["counts"]
    assert "takes no message" in _refused(
        external_services,
        known,
        "mirror",
        {
            "messages": [
                {"channel": "eng-oncall", "user": "claire", "ts": "mirror+00:00:00.000001", "text": "Too late."}
            ]
        },
    )
    assert "takes no message" in _refused(
        external_services,
        known,
        "mirror",
        {"messages": [{"channel": "eng-oncall", "ts": "1774000000.000000", "deleted_ts": "mirror+00:00:00.000001"}]},
    )
    assert "takes no change" in _refused(
        external_services, known, "mirror", {"channels": [{"name": "eng-oncall", "members": ["claire"]}]}
    )
    assert "takes no change" in _refused(
        external_services,
        known,
        "mirror",
        {"channels": [{"name": "eng-oncall", "renamed_to": "oncall", "renamed_ts": "mirror+00:00:00.000001"}]},
    )
    assert "takes no change" in _refused(
        external_services,
        known,
        "mirror",
        {"channels": [{"name": "eng-oncall", "archived_ts": "mirror+00:00:00.000001"}]},
    )
    assert _control(external_services, "health")["counts"] == before


def test_an_update_removes_the_members_a_channel_lists_as_left(external_services: RunningExternalServices) -> None:
    """A member who left is no member, is listed the channel no more and posts in it no more, whatever
    they posted before, until `members` names them again; a channel keeps at least one member."""
    channel_id = _channel_id(external_services, "eng-oncall")
    ids = _user_ids(external_services)
    assert "claire" in _members(external_services, "eng-oncall")
    known = _slack_seed_known()

    known = _checked(external_services, known, "mirror", {"channels": [{"name": "eng-oncall", "left": ["claire"]}]})

    assert _members(external_services, "eng-oncall") == {"morgan.reyes", "pagerbot"}
    assert channel_id not in [
        ch["id"] for ch in _slack(external_services, "users.conversations", user=ids["claire"])["channels"]
    ]
    assert _counts_row(external_services, channel_id) is not None
    assert "who left the channel" in _refused(
        external_services,
        known,
        "mirror",
        {"messages": [{"channel": "eng-oncall", "user": "claire", "ts": "mirror+00:00:00.000001", "text": "Back?"}]},
    )
    # Another file's message dates the channel again and does not bring her back.
    known = _checked(
        external_services,
        known,
        "mirror",
        {
            "messages": [
                {"channel": "eng-oncall", "user": "morgan.reyes", "ts": "mirror+00:00:00.000001", "text": "Noted."}
            ]
        },
    )
    assert "claire" not in _members(external_services, "eng-oncall")
    known = _checked(external_services, known, "mirror", {"channels": [{"name": "eng-oncall", "members": ["claire"]}]})
    assert "claire" in _members(external_services, "eng-oncall")
    known = _checked(
        external_services,
        known,
        "mirror",
        {"messages": [{"channel": "eng-oncall", "user": "claire", "ts": "mirror+00:00:00.000002", "text": "Back."}]},
    )
    assert "no member" in _refused(
        external_services, known, "mirror", {"channels": [{"name": "announcements", "left": ["pagerbot"]}]}
    )
    assert "no member" in _refused(
        external_services, known, "mirror", {"channels": [{"name": "announcements", "left": ["claire"]}]}
    )
    assert "both members and left" in _refused(
        external_services,
        known,
        "mirror",
        {"channels": [{"name": "eng-oncall", "members": ["claire"], "left": ["claire"]}]},
    )
    assert "unknown member nobody" in _refused(
        external_services, known, "mirror", {"channels": [{"name": "eng-oncall", "left": ["nobody"]}]}
    )


def test_a_renamed_channel_is_served_with_its_previous_names_newest_first(
    external_services: RunningExternalServices,
) -> None:
    """conversations.info, conversations.list and users.conversations serve a channel's earlier
    names, an empty list for a channel never renamed, and none for a dm."""
    channel_id = _channel_id(external_services, "eng-oncall")
    dms = _dms(external_services)
    assert _slack(external_services, "conversations.info", channel=channel_id)["channel"]["previous_names"] == []
    known = _checked(
        external_services,
        _slack_seed_known(),
        "mirror",
        {"channels": [{"name": "eng-oncall", "renamed_to": "oncall", "renamed_ts": "mirror+00:00:00"}]},
    )
    _checked(
        external_services,
        known,
        "mirror",
        {"channels": [{"name": "oncall", "renamed_to": "on-call", "renamed_ts": "mirror+00:00:00.000001"}]},
    )

    info = _slack(external_services, "conversations.info", channel=channel_id)["channel"]
    listed = _slack(external_services, "conversations.list")["channels"]
    mine = _slack(external_services, "users.conversations", types="public_channel,im,mpim")["channels"]

    assert (info["name"], info["previous_names"]) == ("on-call", ["oncall", "eng-oncall"])
    assert {channel["name"]: channel["previous_names"] for channel in listed} == {
        "announcements": [],
        "on-call": ["oncall", "eng-oncall"],
    }
    assert {channel["id"]: channel.get("previous_names") for channel in mine} == {
        channel_id: ["oncall", "eng-oncall"],
        dms["im"]["id"]: None,
        dms["mpim"]["id"]: None,
    }


def test_a_channel_renamed_through_the_api_is_served_with_its_previous_names(
    external_services: RunningExternalServices,
) -> None:
    """conversations.rename records the name a channel had, as an update's rename does; a refused
    rename records nothing."""
    created = _slack(external_services, "conversations.create", name="drafts")["channel"]
    renamed = _slack(external_services, "conversations.rename", channel=created["id"], name="drafts-2")
    assert (renamed["channel"]["name"], renamed["channel"]["previous_names"]) == ("drafts-2", ["drafts"])
    assert _slack(external_services, "conversations.rename", channel=created["id"], name="eng-oncall")["ok"] is False
    _slack(external_services, "conversations.rename", channel=created["id"], name="drafts-3")

    info = _slack(external_services, "conversations.info", channel=created["id"])["channel"]
    assert (info["name"], info["previous_names"]) == ("drafts-3", ["drafts-2", "drafts"])


def test_the_checks_and_the_launcher_read_a_null_channel_change_or_deletion_alike(
    external_services: RunningExternalServices,
) -> None:
    """A change key that is present is stated whatever its value: a null `left`, `renamed_to` or
    `renamed_ts` is refused, as is a null `archived_ts` on a channel nothing may change; a null
    `archived_ts` on a held channel archives nothing, and a null `deleted_ts` deletes nothing."""
    known = _slack_seed_known()
    for change in ({"left": None}, {"renamed_to": None}, {"renamed_ts": None}):
        _refused(external_services, known, "mirror", {"channels": [{"name": "eng-oncall", **change}]})
    _refused(external_services, known, "mirror", {"channels": [{"name": "brand-new", "archived_ts": None}]})

    _checked(
        external_services,
        known,
        "mirror",
        {
            "channels": [{"name": "eng-oncall", "archived_ts": None}],
            "messages": [{**_PLACEABLE_MESSAGE, "ts": "mirror+00:00:00", "deleted_ts": None}],
        },
    )

    channel_id = _channel_id(external_services, "eng-oncall")
    assert _slack(external_services, "conversations.info", channel=channel_id)["channel"]["is_archived"] is False
    history = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    assert any(message["text"] == _PLACEABLE_MESSAGE["text"] for message in history)


def test_an_update_edits_an_issue_it_names_with_a_later_updated_at(external_services: RunningExternalServices) -> None:
    edit = {
        "issues": [
            {
                "identifier": "ENG-2",
                "team": "ENG",
                "state": "Done",
                "title": "Fix route normalization",
                "updated_at": "mirror+00:00:00",
            }
        ]
    }

    added = _add_after(external_services, "linear", "mirror", edit)
    repeat = _add_after(
        external_services, "linear", "mirror", {"issues": [{"identifier": "ENG-2", "team": "ENG", "title": "again"}]}
    )
    # An absolute updated_at is how a seed writes an issue's own instant, so on a held identifier it
    # is a copied entry and not an edit, as the harness's checks read it.
    absolute = _add_after(
        external_services,
        "linear",
        "mirror",
        {
            "issues": [
                {"identifier": "ENG-2", "team": "ENG", "title": "again", "updated_at": "2026-03-21T00:00:00.000Z"}
            ]
        },
    )

    assert added.status_code == 200, added.text
    assert added.json()["added"] == {"linear_issues": 0, "linear_comments": 0, "linear_edits": 1}
    ended = _control(external_services, "health")["step_ends"]["mirror"]["last_request_at"]
    issue = _linear(external_services, '{ issue(id: "ENG-2") { title updatedAt completedAt state { name } } }')
    assert issue.json()["data"]["issue"] == {
        "title": "Fix route normalization",
        "updatedAt": ended,
        "completedAt": ended,
        "state": {"name": "Done"},
    }
    assert repeat.status_code == 400 and "updated_at" in repeat.json()["error"]
    assert absolute.status_code == 400 and absolute.json()["error"] == repeat.json()["error"]
    assert _issue_titles(external_services)["ENG-2"] == "Fix route normalization"


def _dms(services: RunningExternalServices) -> dict[str, dict[str, Any]]:
    """The token's dms by kind: its im and its mpim."""
    listed = _slack(services, "conversations.list", types="im,mpim")["channels"]
    return {"im" if channel["is_im"] else "mpim": channel for channel in listed}


def _slack_post(services: RunningExternalServices, method: str, **fields: str) -> dict[str, Any]:
    return httpx2.post("{}/api/{}".format(services.slack_url, method), data=fields, headers=_SLACK_HEADERS).json()


def _search(services: RunningExternalServices, query: str, **params: str) -> list[str]:
    return [match["ts"] for match in _slack(services, "search.messages", query=query, **params)["messages"]["matches"]]


def _day_after(ts: str) -> str:
    return (datetime.fromtimestamp(float(ts), tz=UTC).date() + timedelta(days=1)).isoformat()


def test_a_dm_is_listed_by_its_type_and_read_like_a_channel_by_its_members(
    external_services: RunningExternalServices,
) -> None:
    user_ids = _user_ids(external_services)
    dms = _dms(external_services)
    im, mpim = dms["im"], dms["mpim"]

    # A dm is listed under its own type alone, under Slack's id prefixes: D for an im, and the G
    # mpims have long carried.
    listed = _slack(external_services, "conversations.list", types="public_channel,private_channel")["channels"]
    assert {channel["name"] for channel in listed} == {"announcements", "eng-oncall"}
    assert (im["id"][0], mpim["id"][0], len(im["id"]), len(mpim["id"])) == ("D", "G", 11, 11)
    assert (im["is_im"], im["is_mpim"], im["is_private"], im["user"]) == (True, False, True, user_ids["claire"])
    assert (mpim["is_im"], mpim["is_mpim"], mpim["name"]) == (False, True, "mpdm-claire--morgan.reyes--pagerbot-1")
    # An im was created at its first message, an mpim at the date its file states.
    mpim_created = int(datetime.fromisoformat("2026-03-01T09:00:00+00:00").timestamp())
    assert (im["created"], mpim["created"]) == (
        _shifted_seconds("1773950000.000000"),
        mpim_created + EXTERNAL_SERVICES_TEST_SHIFT_SECONDS,
    )
    info = _slack(external_services, "conversations.info", channel=im["id"])["channel"]
    assert (info["id"], info["is_im"], info["user"]) == (im["id"], True, user_ids["claire"])
    members = _slack(external_services, "conversations.members", channel=mpim["id"])["members"]
    assert sorted(members) == sorted(user_ids[name] for name in ("claire", "morgan.reyes", "pagerbot"))
    # The im's reply is folded into its thread, and history takes oldest/latest/inclusive as for a channel.
    parent = _shifted("1773950000.000000")
    history = _slack(external_services, "conversations.history", channel=im["id"])["messages"]
    assert [(message["ts"], message["reply_count"]) for message in history] == [(parent, 1)]
    after_parent = _slack(external_services, "conversations.history", channel=im["id"], oldest=parent)
    from_parent = _slack(external_services, "conversations.history", channel=im["id"], oldest=parent, inclusive="1")
    assert (after_parent["messages"], [message["ts"] for message in from_parent["messages"]]) == ([], [parent])
    replies = _slack(external_services, "conversations.replies", channel=im["id"], ts=parent)["messages"]
    assert [message["ts"] for message in replies] == [parent, _shifted("1774000300.000000")]
    # Search reaches a dm through in:@user and names it as Slack does.
    found = _slack(external_services, "search.messages", query="latency in:@claire")["messages"]["matches"]
    assert [
        (match["ts"], match["channel"]["id"], match["channel"]["is_im"], match["channel"]["name"]) for match in found
    ] == [(parent, im["id"], True, user_ids["claire"])]
    assert _search(external_services, "thursday") == [_shifted("1773980000.000000")]


def test_a_message_to_the_members_own_id_lands_in_their_im_with_themselves(
    external_services: RunningExternalServices,
) -> None:
    own_id = _slack(external_services, "auth.test")["user_id"]
    seeded_im = _dms(external_services)["im"]["id"]

    # Slack takes a member's own id as a channel and answers with the im it stands for.
    posted = _slack_post(external_services, "chat.postMessage", channel=own_id, text="a trial run of the digest")
    assert (posted["ok"], posted["channel"][0], posted["message"]["user"]) == (True, "D", own_id)
    own_im = posted["channel"]
    assert own_im != seeded_im
    info = _slack(external_services, "conversations.info", channel=own_im)["channel"]
    assert (info["is_im"], info["user"]) == (True, own_id)
    assert _slack(external_services, "conversations.members", channel=own_im)["members"] == [own_id]
    history = _slack(external_services, "conversations.history", channel=own_im)["messages"]
    assert [message["text"] for message in history] == ["a trial run of the digest"]

    # A JSON body lands in the same im, and opening a conversation with the own id alone answers it.
    as_json = httpx2.post(
        "{}/api/chat.postMessage".format(external_services.slack_url),
        json={"channel": own_id, "text": "and a second one"},
        headers=_SLACK_HEADERS,
    ).json()
    assert (as_json["ok"], as_json["channel"]) == (True, own_im)
    opened = _slack_post(external_services, "conversations.open", users=own_id, return_im="true")
    assert (opened["ok"], opened["channel"]["id"], opened["channel"]["user"]) == (True, own_im, own_id)
    # Search reads the im by the member's own name, as it reads an im with anyone else by theirs.
    own_name = _slack(external_services, "auth.test")["user"]
    assert _search(external_services, "in:@{}".format(own_name)) == [as_json["ts"], posted["ts"]]

    # The im is the member's alone: it is listed with the ims, and no channel gained a message.
    listed = _slack(external_services, "conversations.list", types="im")["channels"]
    assert {channel["id"]: channel["user"] for channel in listed} == {
        seeded_im: _user_ids(external_services)["claire"],
        own_im: own_id,
    }
    joined = _slack(external_services, "users.conversations", types="im")["channels"]
    assert {channel["id"]: channel["user"] for channel in joined} == {
        channel["id"]: channel["user"] for channel in listed
    }
    added = _control(external_services, "changes")["changes"]["slack"]["slack.messages"]["added"]
    assert [(message["channel_id"], message["text"]) for message in added] == [
        (own_im, "a trial run of the digest"),
        (own_im, "and a second one"),
    ]


def test_users_conversations_lists_the_conversations_the_tokens_user_is_in(
    external_services: RunningExternalServices,
) -> None:
    user_ids = _user_ids(external_services)
    dms = _dms(external_services)

    default = _slack(external_services, "users.conversations")
    with_im = _slack(external_services, "users.conversations", types="public_channel,im")
    dms_only = _slack(external_services, "users.conversations", types="im,mpim")
    first = _slack(external_services, "users.conversations", types="public_channel,im,mpim", limit="2")
    rest = _slack(
        external_services,
        "users.conversations",
        types="public_channel,im,mpim",
        limit="2",
        cursor=first["response_metadata"]["next_cursor"],
    )
    pagerbots = _slack(
        external_services, "users.conversations", user=user_ids["pagerbot"], types="public_channel,mpim"
    )

    # Morgan posted in eng-oncall and is no member of announcements, which conversations.list lists too.
    assert {channel["name"] for channel in _slack(external_services, "conversations.list")["channels"]} == {
        "announcements",
        "eng-oncall",
    }
    assert [channel["name"] for channel in default["channels"]] == ["eng-oncall"]
    assert default["response_metadata"] == {"next_cursor": ""}
    assert "is_member" not in default["channels"][0] and "num_members" not in default["channels"][0]
    assert {channel["id"] for channel in with_im["channels"]} == {
        _channel_id(external_services, "eng-oncall"),
        dms["im"]["id"],
    }
    assert {channel["id"] for channel in dms_only["channels"]} == {dms["im"]["id"], dms["mpim"]["id"]}
    assert len(first["channels"]) == 2 and first["response_metadata"]["next_cursor"]
    assert {channel["id"] for channel in first["channels"] + rest["channels"]} == {
        _channel_id(external_services, "eng-oncall"),
        dms["im"]["id"],
        dms["mpim"]["id"],
    }
    assert rest["response_metadata"] == {"next_cursor": ""}
    assert {channel["id"] for channel in pagerbots["channels"]} == {
        _channel_id(external_services, "eng-oncall"),
        dms["mpim"]["id"],
    }
    assert _slack(external_services, "users.conversations", cursor="CNOSUCH") == {
        "ok": False,
        "error": "invalid_cursor",
    }
    assert _slack(external_services, "users.conversations", user="UNOSUCH") == {
        "ok": False,
        "error": "user_not_found",
    }
    assert [
        channel["name"] for channel in _slack(external_services, "users.conversations", limit="-1")["channels"]
    ] == ["eng-oncall"]
    assert _control(external_services, "health")["unsupported_calls"] == {}


def test_search_all_answers_search_messages_messages_and_no_files(external_services: RunningExternalServices) -> None:
    for params in ({"query": "latency"}, {"query": "latency", "sort": "timestamp", "count": "2", "page": "2"}):
        messages = _slack(external_services, "search.messages", **params)
        everything = _slack(external_services, "search.all", **params)

        count, page = int(params.get("count", "20")), int(params.get("page", "1"))
        assert everything == {
            **messages,
            "files": {
                "total": 0,
                "paging": {"count": count, "total": 0, "page": page, "pages": 0},
                "pagination": {
                    "total_count": 0,
                    "page": page,
                    "per_page": count,
                    "page_count": 0,
                    "first": 0,
                    "last": 0,
                },
                "matches": [],
            },
            "posts": {"total": 0, "matches": []},
        }
    assert _control(external_services, "health")["unsupported_calls"] == {}
    # A gap of its query is counted under search.all.
    _slack(external_services, "search.all", query="latency has:link")
    assert _control(external_services, "health")["unsupported_calls"] == {"slack:search.all:has": 1}


def test_search_finds_a_posted_message_and_reads_a_date_as_written(external_services: RunningExternalServices) -> None:
    """A message posted in the trial is stamped with the box's clock, and a seed's under a time shift
    with dates ending the day before the trial: both are found by the dates an agent reads off them,
    with no shift applied to the query."""
    channel_id = _channel_id(external_services, "eng-oncall")
    posted = _slack_post(external_services, "chat.postMessage", channel=channel_id, text="latency latency postmortem")

    assert posted["ok"], posted
    assert _search(external_services, "postmortem") == [posted["ts"]]
    assert _search(external_services, "postmortem after:{}".format(_day_after(posted["ts"]))) == []
    posted_day = datetime.fromtimestamp(float(posted["ts"]), tz=UTC).date()
    assert _search(external_services, "postmortem after:{}".format(posted_day - timedelta(days=1))) == [posted["ts"]]
    assert _search(external_services, "postmortem on:{}".format(posted_day)) == [posted["ts"]]
    on_the_19th = [_shifted(ts) for ts in ("1773950000.000000", "1773900600.000000", "1773900000.000000")]
    assert _search(external_services, "on:{}".format(_shifted_date("2026-03-19")), sort="timestamp") == on_the_19th
    assert _search(external_services, "during:{}".format(_shifted_date("2026-03-19"))) == _search(
        external_services, "on:{}".format(_shifted_date("2026-03-19"))
    )
    after_the_19th = [_shifted(ts) for ts in ("1774000300.000000", "1774000000.000000", "1773980000.000000")]
    assert (
        _search(external_services, "after:{}".format(_shifted_date("2026-03-19")), sort="timestamp") == after_the_19th
    )
    # yesterday is the day before the trial's present, which the shifted seed's data ends on.
    assert _search(external_services, "on:yesterday", sort="timestamp") == after_the_19th
    before_the_19th = _search(external_services, "before:{}".format(_shifted_date("2026-03-19")), sort="timestamp")
    assert before_the_19th == [_shifted("1769123456.000000"), posted["ts"]]
    month = _shifted_date("2026-03-19")[:7]
    assert len(_search(external_services, "during:{}".format(month))) == 6
    # A date the fake cannot read matches nothing, and is counted as a gap.
    assert _search(external_services, "latency during:march") == []
    assert _control(external_services, "health")["unsupported_calls"] == {"slack:search.messages:during": 1}


def test_search_sorts_by_score_or_timestamp_and_pages_as_slack_does(
    external_services: RunningExternalServices,
) -> None:
    posted = _slack_post(
        external_services,
        "chat.postMessage",
        channel=_channel_id(external_services, "eng-oncall"),
        text="latency latency postmortem",
    )
    seeded = [_shifted(ts) for ts in ("1774000000.000000", "1773950000.000000", "1773900000.000000")]

    # The posted message says latency twice and is the oldest of them, as the box's clock is ten
    # years behind the shifted seed's.
    assert _search(external_services, "latency") == [posted["ts"], *seeded]
    assert _search(external_services, "latency", sort="timestamp") == [*seeded, posted["ts"]]
    assert _search(external_services, "latency", sort="timestamp", sort_dir="asc") == [posted["ts"], *reversed(seeded)]
    second = _slack(external_services, "search.messages", query="latency", sort="timestamp", count="3", page="2")
    assert [match["ts"] for match in second["messages"]["matches"]] == [posted["ts"]]
    assert second["messages"]["paging"] == {"count": 3, "total": 4, "page": 2, "pages": 2}
    assert second["messages"]["pagination"] == {
        "total_count": 4,
        "page": 2,
        "per_page": 3,
        "page_count": 2,
        "first": 4,
        "last": 4,
    }
    # is:thread is a thread's parent and its replies, as Slack reads it; any other is: is a gap.
    parent, reply = _shifted("1773900000.000000"), _shifted("1773900600.000000")
    in_threads = _search(external_services, "is:thread in:#eng-oncall")
    assert {parent, reply} <= set(in_threads) and _shifted("1774000000.000000") not in in_threads
    assert _search(external_services, "latency is:starred") == []
    # An operator the fake does not read matches nothing and is counted.
    assert _search(external_services, "latency has:link") == []
    assert _search(external_services, "latency -postmortem") == []
    assert _search(external_services, "laten*") == []
    assert _control(external_services, "health")["unsupported_calls"] == {
        "slack:search.messages:is": 1,
        "slack:search.messages:has": 1,
        "slack:search.messages:exclude": 1,
        "slack:search.messages:wildcard": 1,
    }


def test_a_permalink_names_the_workspace_and_a_replys_thread(external_services: RunningExternalServices) -> None:
    channel_id = _channel_id(external_services, "eng-oncall")
    parent, reply = _shifted("1773900000.000000"), _shifted("1773900600.000000")
    im_id = _dms(external_services)["im"]["id"]

    top = _slack(external_services, "chat.getPermalink", channel=channel_id, message_ts=parent)
    threaded = _slack(external_services, "chat.getPermalink", channel=channel_id, message_ts=reply)
    in_im = _slack(external_services, "chat.getPermalink", channel=im_id, message_ts=_shifted("1773950000.000000"))

    base = "https://redwood.slack.com/archives/{}/p".format(channel_id)
    # A thread's parent names the thread too, as Slack's permalinks do; a message in no thread does not.
    assert top == {
        "ok": True,
        "channel": channel_id,
        "permalink": "{}{}?thread_ts={}&cid={}".format(base, parent.replace(".", ""), parent, channel_id),
    }
    assert threaded["permalink"] == "{}{}?thread_ts={}&cid={}".format(base, reply.replace(".", ""), parent, channel_id)
    im_parent = _shifted("1773950000.000000")
    assert in_im["permalink"] == "https://redwood.slack.com/archives/{}/p{}?thread_ts={}&cid={}".format(
        im_id, im_parent.replace(".", ""), im_parent, im_id
    )
    # A search match's permalink names the thread but not the channel, as Slack's do.
    found = _slack(external_services, "search.messages", query="normalization")["messages"]["matches"]
    assert [match["permalink"] for match in found] == [
        "{}{}?thread_ts={}".format(base, reply.replace(".", ""), parent)
    ]
    missing = _slack(external_services, "chat.getPermalink", channel=channel_id, message_ts="1773900000.000000")
    assert missing == {"ok": False, "error": "message_not_found"}


def test_an_update_replies_into_a_seed_thread_named_by_the_seeds_ts(
    external_services: RunningExternalServices,
) -> None:
    """A later step names a seed message's ts as the seed writes it, and the launcher shifts both alike."""
    channel_id = _channel_id(external_services, "eng-oncall")
    parent = _shifted("1773900000.000000")

    added = _add(external_services, "slack", external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "slack"))
    posted = _slack_post(external_services, "chat.postMessage", channel=channel_id, thread_ts=parent, text="Ack.")

    assert added.status_code == 200, added.text
    olivia = _user_ids(external_services)["olivia_chen"]
    replies = _slack(external_services, "conversations.replies", channel=channel_id, ts=parent)["messages"]
    # The parent first, then its replies oldest first: the one posted, which the box's clock stamps
    # ten years before the shifted seed, the seed's and the update's.
    assert [message["ts"] for message in replies] == [
        parent,
        posted["ts"],
        _shifted("1773900600.000000"),
        _shifted("1774050600.000000"),
    ]
    assert (replies[0]["reply_count"], replies[0]["thread_ts"]) == (3, parent)
    # The posted reply is the thread's oldest, so the update's stays its latest.
    stored = _control(external_services, "state")["slack"]["collections"]["slack.messages"]["items"]
    assert [m["latest_reply"] for m in stored if m["channel_id"] == channel_id and m["ts"] == parent] == [
        _shifted("1774050600.000000")
    ]
    assert olivia in replies[0]["reply_users"]
    history = _slack(external_services, "conversations.history", channel=channel_id)["messages"]
    assert _shifted("1774050600.000000") not in [message["ts"] for message in history]
    # A reply posted in the trial makes a message with none a thread's parent.
    lone = _shifted("1774000000.000000")
    _slack_post(external_services, "chat.postMessage", channel=channel_id, thread_ts=lone, text="Tracked in ENG-2.")
    lone_parent = _slack(external_services, "conversations.replies", channel=channel_id, ts=lone)["messages"][0]
    assert (lone_parent["ts"], lone_parent["thread_ts"], lone_parent["reply_count"]) == (lone, lone, 1)


def test_linear_answers_a_nested_filter_ordered_by_update(external_services: RunningExternalServices) -> None:
    answer = _linear(
        external_services,
        '{ issues(filter: {team: {key: {eq: "ENG"}}, state: {type: {neq: "completed"}}, '
        'assignee: {name: {containsIgnoreCase: "baird"}}}, orderBy: updatedAt) '
        "{ nodes { identifier estimate state { name } inverseRelations { nodes { type issue { identifier } } } } } }",
    )

    assert answer.status_code == 200
    assert answer.json()["data"]["issues"]["nodes"] == [
        {
            "identifier": "ENG-2",
            "estimate": 3,
            "state": {"name": "In Progress"},
            "inverseRelations": {"nodes": [{"type": "blocks", "issue": {"identifier": "ENG-1"}}]},
        }
    ]


def test_a_date_filter_takes_a_duration_from_the_trials_present(external_services: RunningExternalServices) -> None:
    """ENG-1 was created 18 days and 15 hours before the anchor and ENG-2 a day and 15 hours before,
    and the anchor is shifted to the trial's start."""

    def created_within(duration: str) -> list[str]:
        answer = _linear(
            external_services,
            '{ issues(filter: {createdAt: {gt: "%s"}}) { nodes { identifier } } }' % duration,
        )
        return sorted(issue["identifier"] for issue in answer.json()["data"]["issues"]["nodes"])

    assert created_within("-P1W") == ["ENG-2"]
    assert created_within("-P2W4DT12H") == ["ENG-2"]
    assert created_within("-P2W4DT16H") == ["ENG-1", "ENG-2"]
    assert created_within("-P3W") == ["ENG-1", "ENG-2"]
    assert created_within("-P1M") == ["ENG-1", "ENG-2"]
    assert created_within("P1D") == []
    assert _control(external_services, "health")["unsupported_calls"] == {}


def test_the_active_cycle_is_the_one_spanning_the_trials_present(external_services: RunningExternalServices) -> None:
    """The launcher is told the trial started 200 days after the anchor, so the cycle spanning the
    anchor is active, whatever day the wall clock reads."""
    added = _add(
        external_services,
        "linear",
        json.dumps(
            {
                "cycles": [
                    {
                        "team": "ENG",
                        "name": "2026-W12",
                        "number": 12,
                        "starts_at": "2026-03-20T00:00:00.000Z",
                        "ends_at": "2026-03-27T00:00:00.000Z",
                    }
                ]
            }
        ),
    )

    answer = _linear(
        external_services,
        '{ team(id: "ENG") { activeCycle { name } } cycles(filter: {isActive: {eq: true}}) { nodes { name } } }',
    )

    assert added.status_code == 200, added.text
    assert answer.json()["data"] == {
        "team": {"activeCycle": {"name": "2026-W12"}},
        "cycles": {"nodes": [{"name": "2026-W12"}]},
    }


def test_only_a_seeded_token_authenticates(external_services: RunningExternalServices) -> None:
    slack_answer = httpx2.get(
        "{}/api/conversations.list".format(external_services.slack_url), headers={"Authorization": "Bearer xoxb-other"}
    )
    linear_answer = _linear(external_services, "{ viewer { name } }", token="lin_api_other")
    anonymous = httpx2.get("{}/api/conversations.list".format(external_services.slack_url))

    assert slack_answer.json()["ok"] is False
    assert anonymous.json() == {"ok": False, "error": "not_authed"}
    assert linear_answer.status_code == 401


def test_an_update_lands_on_its_own_service_with_the_seeds_shift(external_services: RunningExternalServices) -> None:
    slack_added = _add(
        external_services, "slack", external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "slack")
    )
    after_slack = _control(external_services, "health")["counts"]
    linear_added = _add(
        external_services, "linear", external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "linear")
    )

    assert (slack_added.status_code, slack_added.json()["added"]) == (200, {**_NO_SLACK_CHANGES, "slack_messages": 2})
    # Each service's update is its own request: Slack's left Linear holding what it was seeded with.
    assert (after_slack["slack"]["messages"], after_slack["linear"]["issues"]) == (9, 2)
    assert (linear_added.status_code, linear_added.json()["added"]) == (
        200,
        {"linear_issues": 1, "linear_comments": 0, "linear_edits": 0},
    )
    history = _slack(external_services, "conversations.history", channel=_channel_id(external_services, "eng-oncall"))
    assert history["messages"][0]["ts"] == _shifted("1774050000.000000")
    issue = _linear(external_services, '{ issue(id: "ENG-3") { title createdAt labels { nodes { name } } } }')
    assert issue.json()["data"]["issue"] == {
        "title": "Invoice line alignment",
        "createdAt": _shifted_iso("2026-03-20T18:00:00.000Z"),
        "labels": {"nodes": [{"name": "billing"}]},
    }


def test_a_refused_update_leaves_its_store_as_it_was(external_services: RunningExternalServices) -> None:
    before = _control(external_services, "health")["counts"]

    refused = _add(
        external_services,
        "linear",
        external_services_fixture_text(EXTERNAL_SERVICES_REFUSED_UPDATE_FIXTURE, "linear"),
    )

    assert refused.status_code == 400
    assert "linear state not found: No Such State" in refused.json()["error"]
    # The update's first issue was placeable and went in before its second was refused, and is gone again.
    assert _control(external_services, "health")["counts"] == before
    assert sorted(_issue_titles(external_services)) == ["ENG-1", "ENG-2"]
    # The store still takes an update after one was rolled back.
    retried = _add(
        external_services, "linear", external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "linear")
    )
    assert retried.status_code == 200
    assert _control(external_services, "health")["counts"]["linear"]["issues"] == before["linear"]["issues"] + 1


def test_an_update_goes_to_a_served_service_by_name_and_nowhere_else(
    external_services: RunningExternalServices,
) -> None:
    update_text = external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "slack")
    before = _control(external_services, "health")["counts"]

    unnamed = httpx2.post("{}/_control/records".format(external_services.control_url), content=update_text)
    unknown = _add(external_services, "github", update_text)

    assert (unnamed.status_code, unnamed.json()) == (404, {"error": "unknown control route"})
    assert (unknown.status_code, unknown.json()["error"]) == (
        400,
        "the github service was not seeded, so it takes no update",
    )
    assert _control(external_services, "health")["counts"] == before


def test_the_control_endpoints_are_on_the_control_port_only(external_services: RunningExternalServices) -> None:
    """A workspace's requests are pointed at the service ports, so nothing there may dump the stores,
    read the log, or add records."""
    before = _control(external_services, "health")["counts"]
    update_text = external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "slack")

    answers = [
        httpx2.get("{}/_control/{}".format(service_url, route), headers=headers)
        for service_url, headers in (
            (external_services.slack_url, _SLACK_HEADERS),
            (external_services.linear_url, {"Authorization": _LINEAR_TOKEN}),
        )
        for route in ("health", "state", "log")
    ]
    answers.append(
        httpx2.post(
            "{}/_control/records/slack".format(external_services.slack_url),
            content=update_text,
            headers=_SLACK_HEADERS,
        )
    )

    for answer in answers:
        assert answer.status_code == 404, (answer.request.url, answer.text[:200])
        assert not {"counts", "shift_ms", "added", "dumped_at"} & set(answer.json())
    after = _control(external_services, "health")["counts"]
    assert (after["slack"], after["linear"]) == (before["slack"], before["linear"])
    # Unlike a request to the control port, each of these reached a fake and is in its log.
    assert after["requests"] == {"slack": 4, "linear": 3, "google": 0}


def test_a_directory_holding_one_seed_serves_that_service_alone(
    slack_only_external_services: RunningExternalServices,
) -> None:
    health = _control(slack_only_external_services, "health")
    dump = _control(slack_only_external_services, "state")
    refused = _add(
        slack_only_external_services,
        "linear",
        external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "linear"),
    )

    assert sorted(slack_only_external_services.service_urls) == ["slack"]
    assert health["services"] == ["slack"]
    assert sorted(health["counts"]) == ["requests", "slack"]
    assert health["counts"]["requests"] == {"slack": 0}
    assert "linear" not in dump
    assert (refused.status_code, refused.json()["error"]) == (
        400,
        "the linear service was not seeded, so it takes no update",
    )
    assert _slack(slack_only_external_services, "auth.test")["user"] == "morgan.reyes"


def test_a_seed_that_leaves_the_time_shift_out_is_served_as_written(
    slack_only_external_services: RunningExternalServices,
) -> None:
    added = _add(
        slack_only_external_services,
        "slack",
        external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "slack"),
    )
    history = _slack(
        slack_only_external_services,
        "conversations.history",
        channel=_channel_id(slack_only_external_services, "eng-oncall"),
    )

    assert added.status_code == 200
    assert _control(slack_only_external_services, "health")["shift_ms"] == 0
    assert _control(slack_only_external_services, "state")["shift_ms"] == 0
    # The update's message is the newest, and it too keeps the timestamp its file states.
    assert [message["ts"] for message in history["messages"]] == [
        "1774050000.000000",
        "1774000000.000000",
        "1773900000.000000",
    ]


def test_a_request_for_a_services_other_host_is_not_found_and_counted(
    external_services: RunningExternalServices,
) -> None:
    """The curl shim points every host of a service at its fake and names the host the request was
    for; only the API host is served."""
    slack_file = httpx2.get(
        "{}/files-pri/T1-F1/report.pdf".format(external_services.slack_url),
        headers={**_SLACK_HEADERS, "X-Forwarded-Host": "files.slack.com"},
    )
    # The path is one the API host serves, so only the named host can be what refuses it.
    sibling_api = httpx2.get(
        "{}/api/auth.test".format(external_services.slack_url),
        headers={**_SLACK_HEADERS, "X-Forwarded-Host": "redwood.slack.com"},
    )
    linear_upload = httpx2.post(
        "{}/graphql".format(external_services.linear_url),
        json={"query": "{ viewer { name } }"},
        headers={"Authorization": _LINEAR_TOKEN, "X-Forwarded-Host": "uploads.linear.app"},
    )
    primary = httpx2.get(
        "{}/api/auth.test".format(external_services.slack_url),
        headers={**_SLACK_HEADERS, "X-Forwarded-Host": "slack.com"},
    )

    assert (slack_file.status_code, slack_file.json()) == (404, {"ok": False, "error": "unknown_method"})
    assert (sibling_api.status_code, sibling_api.json()) == (404, {"ok": False, "error": "unknown_method"})
    assert (linear_upload.status_code, linear_upload.json()) == (404, {"errors": [{"message": "Not Found"}]})
    assert (primary.status_code, primary.json()["user"]) == (200, "morgan.reyes")
    expected_counts = {
        "slack:host:files.slack.com": 1,
        "slack:host:redwood.slack.com": 1,
        "linear:host:uploads.linear.app": 1,
    }
    assert _control(external_services, "health")["unsupported_calls"] == expected_counts
    assert _control(external_services, "state")["unsupported_calls"] == expected_counts
    assert [(line["url"], line["unsupported"]) for line in _control(external_services, "log")] == [
        ("https://files.slack.com/files-pri/T1-F1/report.pdf", "slack:host:files.slack.com"),
        ("https://redwood.slack.com/api/auth.test", "slack:host:redwood.slack.com"),
        ("https://uploads.linear.app/graphql", "linear:host:uploads.linear.app"),
        ("https://slack.com/api/auth.test", None),
    ]


def test_linear_serves_an_issues_label_ids_and_a_comments_issue_id_from_the_store(
    external_services: RunningExternalServices,
) -> None:
    """A downloader that asks for ids rather than nested objects gets the same records: an issue's
    `labelIds` are its labels' ids in their order, a comment's `issueId` is its issue's, and neither
    is counted as a gap. The fake holds no comment threads, so a comment's `parentId` is null."""
    answer = _linear(
        external_services,
        "{ issues { nodes { id identifier labelIds labels { nodes { id } } delegate { id } } } "
        "comments { nodes { issueId parentId } } viewer { avatarUrl app } }",
    )

    assert answer.status_code == 200 and "errors" not in answer.json()
    data = answer.json()["data"]
    issues = {node["identifier"]: node for node in data["issues"]["nodes"]}
    assert issues["ENG-1"]["labelIds"] == [label["id"] for label in issues["ENG-1"]["labels"]["nodes"]]
    assert len(issues["ENG-1"]["labelIds"]) == 1
    assert issues["ENG-2"]["labelIds"] == []
    assert all(node["delegate"] is None for node in issues.values())
    assert data["comments"]["nodes"] == [{"issueId": issues["ENG-2"]["id"], "parentId": None}]
    assert data["viewer"] == {"avatarUrl": None, "app": False}
    assert _control(external_services, "health")["unsupported_calls"] == {}


def test_a_public_linear_field_or_argument_the_fake_lacks_is_answered_empty_and_counted(
    external_services: RunningExternalServices,
) -> None:
    """Linear's public schema validates every query, so a field or argument Linear has and the fake
    does not is answered as its type's empty value and counted, while one Linear itself does not have
    is refused as Linear refuses it, uncounted: that is the caller's mistake, not the fake's gap."""
    nullable = _linear(external_services, "{ viewer { name timezone } }")
    _linear(external_services, "{ viewer { timezone } }")
    non_null = _linear(external_services, "{ viewer { guest organization { name } } projects { nodes { slugId } } }")
    root = _linear(external_services, "{ initiatives { nodes { name } pageInfo { hasNextPage } } }")
    argument = _linear(external_services, "{ issues(sort: [{priority: {order: Descending}}]) { nodes { id } } }")
    filtered = _linear(external_services, "{ issues(filter: {slaStatus: {eq: Breached}}) { nodes { id } } }")
    _linear(external_services, "{ viewer { name } }")
    no_such_field = _linear(external_services, "{ viewer { noSuchField } }")
    no_such_argument = _linear(external_services, "{ issues(noSuchArgument: 1) { nodes { id } } }")
    _linear(external_services, "{ viewer { name }")

    assert nullable.status_code == 200 and "errors" not in nullable.json()
    assert nullable.json()["data"]["viewer"]["timezone"] is None
    assert non_null.json()["data"]["viewer"] == {"guest": False, "organization": {"name": ""}}
    project_nodes = non_null.json()["data"]["projects"]["nodes"]
    assert project_nodes and all(node == {"slugId": ""} for node in project_nodes)
    assert root.json() == {"data": {"initiatives": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
    assert argument.status_code == 200 and argument.json()["data"]["issues"]["nodes"]
    assert filtered.json()["data"] is None
    assert filtered.json()["errors"][0]["message"] == 'Field "slaStatus" is not defined by type "IssueFilter".'
    assert no_such_field.status_code == 400
    assert no_such_field.json()["errors"][0]["message"].startswith('Cannot query field "noSuchField" on type "User"')
    assert no_such_argument.status_code == 400
    assert _control(external_services, "health")["unsupported_calls"] == {
        "linear:field:User.timezone": 2,
        "linear:field:User.guest": 1,
        "linear:field:User.organization": 1,
        "linear:field:Project.slugId": 1,
        "linear:field:Query.initiatives": 1,
        "linear:argument:Query.issues.sort": 1,
        "linear:filter:IssueFilter.slaStatus": 1,
    }
    assert [line["unsupported"] for line in _control(external_services, "log")] == [
        "linear:field:User.timezone",
        "linear:field:User.timezone",
        "linear:field:User.guest",
        "linear:field:Query.initiatives",
        "linear:argument:Query.issues.sort",
        "linear:filter:IssueFilter.slaStatus",
        None,
        None,
        None,
        None,
    ]


def test_an_argument_is_counted_by_the_field_that_ignores_it_and_a_schema_default_is_not(
    external_services: RunningExternalServices,
) -> None:
    """`includeDisabled` is read by no resolver; `includeArchived` is read where issues are listed
    and nowhere else; `includeSubTeams: false` is what the schema gives a caller who says nothing."""
    answer = _linear(
        external_services,
        '{ team(id: "ENG") { members(includeDisabled: true) { nodes { name } } '
        "issues(includeArchived: true, includeSubTeams: false) { nodes { identifier } } "
        "projects(includeArchived: true) { nodes { name } } } }",
    )

    assert answer.status_code == 200 and "errors" not in answer.json()
    assert len(answer.json()["data"]["team"]["issues"]["nodes"]) == 2
    assert _control(external_services, "health")["unsupported_calls"] == {
        "linear:argument:Team.members.includeDisabled": 1,
        "linear:argument:Team.projects.includeArchived": 1,
    }


def test_an_argument_the_fake_serves_is_not_counted_when_no_record_is_listed(
    external_services: RunningExternalServices,
) -> None:
    """The viewer is assigned no issue, so nothing is filtered: the arguments are served all the same."""
    answer = _linear(
        external_services,
        '{ viewer { assignedIssues(filter: {title: {contains: "x"}}, includeArchived: true, orderBy: updatedAt) '
        "{ nodes { id } } } }",
    )

    assert answer.status_code == 200 and "errors" not in answer.json()
    assert answer.json()["data"]["viewer"]["assignedIssues"]["nodes"] == []
    assert _control(external_services, "health")["unsupported_calls"] == {}


def test_a_nested_filter_names_the_type_linear_names(external_services: RunningExternalServices) -> None:
    refused = _linear(
        external_services,
        '{ issues(filter: {assignee: {createdAt: {lt: "P1D"}}, labels: {some: {isGroup: {eq: true}}}}) { nodes { id } } }',
    )

    assert refused.status_code == 200 and refused.json()["data"] is None
    assert refused.json()["errors"][0]["message"] == 'Field "createdAt" is not defined by type "NullableUserFilter".'
    assert _control(external_services, "health")["unsupported_calls"] == {
        "linear:filter:NullableUserFilter.createdAt": 1,
    }


def test_every_graphql_request_goes_through_the_public_schema(external_services: RunningExternalServices) -> None:
    """A mutation is refused as Linear's SDK reads a 403 and counted; a GET carries its document in
    the URL and is validated like a POST. Neither reaches the emulator's own schema."""
    before = _control(external_services, "health")["counts"]["linear"]

    refused = _linear(
        external_services,
        'mutation { issueCreate(input: {teamId: "ENG", title: "x"}) { success } commentCreate(input: {body: "y"}) { success } }',
    )
    got = httpx2.get(
        "{}/graphql".format(external_services.linear_url),
        params={"query": "{ viewer { name } }"},
        headers={"Authorization": _LINEAR_TOKEN},
    )
    invalid_get = httpx2.get(
        "{}/graphql".format(external_services.linear_url),
        params={"query": "{ viewer { noSuchField } }"},
        headers={"Authorization": _LINEAR_TOKEN},
    )
    unvalidated_write = _linear(external_services, "mutation { noSuchMutation { success } }")

    assert refused.status_code == 403
    assert refused.json()["errors"][0]["extensions"]["type"] == "forbidden"
    assert "data" not in refused.json()
    assert (got.status_code, got.json()["data"]["viewer"]["name"]) == (200, "Morgan Reyes")
    assert invalid_get.status_code == 400
    assert unvalidated_write.status_code == 400
    assert _control(external_services, "health")["counts"]["linear"] == before
    assert _control(external_services, "health")["unsupported_calls"] == {
        "linear:mutation:issueCreate": 1,
        "linear:mutation:commentCreate": 1,
    }
    assert [line["unsupported"] for line in _control(external_services, "log")] == [
        "linear:mutation:issueCreate",
        None,
        None,
        None,
    ]


def test_a_write_is_refused_only_when_it_is_the_operation_that_would_run(
    external_services: RunningExternalServices,
) -> None:
    document = (
        'mutation Write { issueCreate(input: {teamId: "ENG", title: "x"}) { success } } query Read { viewer { name } }'
    )

    def post(operation_name: str) -> httpx2.Response:
        return httpx2.post(
            "{}/graphql".format(external_services.linear_url),
            json={"query": document, "operationName": operation_name},
            headers={"Authorization": _LINEAR_TOKEN},
        )

    unknown = post("Nope")
    read = post("Read")
    write = post("Write")

    assert unknown.status_code == 400
    assert unknown.json()["errors"][0]["message"] == 'Unknown operation named "Nope".'
    assert read.json()["data"]["viewer"]["name"] == "Morgan Reyes"
    through_fragment = _linear(
        external_services,
        'mutation { ...Archive } fragment Archive on Mutation { issueArchive(id: "ENG-1") { success } }',
    )

    assert write.status_code == 403
    assert through_fragment.status_code == 403
    assert _control(external_services, "health")["unsupported_calls"] == {
        "linear:mutation:issueCreate": 1,
        "linear:mutation:issueArchive": 1,
    }


def test_a_query_missing_its_required_variable_is_refused_with_400(external_services: RunningExternalServices) -> None:
    answer = _linear(external_services, "query One($id: String!) { issue(id: $id) { identifier } }")

    assert answer.status_code == 400
    assert "data" not in answer.json()
    assert answer.json()["errors"][0]["message"].startswith('Variable "$id" has invalid value')


def test_a_get_carries_its_variables_as_json_in_the_url(external_services: RunningExternalServices) -> None:
    def get(variables: str) -> httpx2.Response:
        return httpx2.get(
            "{}/graphql".format(external_services.linear_url),
            params={"query": "query One($id: String!) { issue(id: $id) { identifier } }", "variables": variables},
            headers={"Authorization": _LINEAR_TOKEN},
        )

    found = get('{"id": "ENG-1"}')
    malformed = get("id=ENG-1")

    assert (found.status_code, found.json()["data"]["issue"]["identifier"]) == (200, "ENG-1")
    assert (malformed.status_code, malformed.json()["errors"][0]["message"]) == (400, "Variables are invalid JSON.")


def test_a_slack_method_the_fake_does_not_have_is_answered_as_slack_does_and_counted(
    external_services: RunningExternalServices,
) -> None:
    asked = httpx2.get(
        "{}/api/admin.users.list".format(external_services.slack_url), params={"limit": "5"}, headers=_SLACK_HEADERS
    )
    posted = httpx2.post("{}/api/admin.users.list".format(external_services.slack_url), headers=_SLACK_HEADERS)
    other = httpx2.get("{}/api/no.such.method".format(external_services.slack_url), headers=_SLACK_HEADERS)
    # A method the fake has, a call that fails for the caller's own reason, and a path that is no method.
    _slack(external_services, "auth.test")
    missing_argument = _slack(external_services, "conversations.history")
    not_a_method = httpx2.get("{}/no/such/path".format(external_services.slack_url), headers=_SLACK_HEADERS)

    for answer in (asked, posted, other):
        assert (answer.status_code, answer.json()) == (200, {"ok": False, "error": "unknown_method"})
    assert missing_argument["ok"] is False and missing_argument["error"] != "unknown_method"
    assert not_a_method.status_code == 404
    assert _control(external_services, "health")["unsupported_calls"] == {
        "slack:admin.users.list": 2,
        "slack:no.such.method": 1,
    }
    assert [(line["status"], line["error"], line["unsupported"]) for line in _control(external_services, "log")] == [
        (200, "unknown_method", "slack:admin.users.list"),
        (200, "unknown_method", "slack:admin.users.list"),
        (200, "unknown_method", "slack:no.such.method"),
        (200, None, None),
        (200, missing_argument["error"], None),
        (404, None, None),
    ]


def test_every_gap_of_one_query_is_counted_once_and_the_log_names_the_first(
    external_services: RunningExternalServices,
) -> None:
    answer = _linear(external_services, "{ viewer { timezone guest } users { nodes { timezone } } }")

    assert answer.json()["data"]["viewer"] == {"timezone": None, "guest": False}
    assert _control(external_services, "health")["unsupported_calls"] == {
        "linear:field:User.timezone": 1,
        "linear:field:User.guest": 1,
    }
    assert [line["unsupported"] for line in _control(external_services, "log")] == ["linear:field:User.timezone"]


def test_introspection_shows_linears_own_schema(external_services: RunningExternalServices) -> None:
    """A workspace agent that introspects sees the fields the real API has, the fake's gaps among them,
    and never a type the fake made up."""
    project = _linear(external_services, '{ __type(name: "Project") { fields { name } } }')
    filters = _linear(external_services, '{ __type(name: "IssueFilter") { kind inputFields { name } } }')

    assert {"lead", "slugId", "status", "issues", "name"} <= {
        f["name"] for f in project.json()["data"]["__type"]["fields"]
    }
    assert filters.json()["data"]["__type"]["kind"] == "INPUT_OBJECT"
    assert {"slaStatus", "title", "state"} <= {f["name"] for f in filters.json()["data"]["__type"]["inputFields"]}


def test_an_update_that_is_not_json_is_refused_as_one(external_services: RunningExternalServices) -> None:
    before = _control(external_services, "health")["counts"]

    for body in ("not json", "", '{"issues": ['):
        refused = _add(external_services, "linear", body)
        assert (refused.status_code, refused.json()) == (400, {"ok": False, "error": "the update is not JSON"})

    assert _control(external_services, "health")["counts"] == before


def test_the_launcher_takes_every_fixture_the_checks_accept(external_services: RunningExternalServices) -> None:
    """The checks promise that a file they accept is one the launcher takes. The launcher is already
    serving the seeds the checks accepted; each update follows them."""
    for service in SERVICES:
        seed = parse_service_seed(
            service, external_services_fixture_text(EXTERNAL_SERVICES_SEED_FIXTURE, service.name), "seed"
        )
        update_text = external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, service.name)
        parse_service_update(service, update_text, seed.known, "update")

        added = _add(external_services, service.name, update_text)

        assert added.status_code == 200, (service.name, added.text)


def test_the_launcher_takes_each_way_of_naming_a_record_the_checks_accept(
    external_services: RunningExternalServices,
) -> None:
    """Linear's references may be made more than one way, and the checks and the launcher have to
    agree on each: a state by its type, a person by email, a cycle by its number, a label of the
    issue's own team, and the default states of a team listed without any."""
    linear = service_named("linear")
    known = parse_service_seed(
        linear, external_services_fixture_text(EXTERNAL_SERVICES_SEED_FIXTURE, "linear"), "seed"
    ).known
    issue = {"team": "ENG", "title": "Named another way", "created_at": "2026-03-20T21:00:00.000Z"}
    updates: list[dict[str, Any]] = [
        {"issues": [{**issue, "identifier": "ENG-10", "state": "started"}]},
        {
            "issues": [
                {
                    **issue,
                    "identifier": "ENG-15",
                    "state": "Planned",
                    "created_at": "2026-03-20T23:00:00+02:00",
                    "updated_at": "2026-03-20T14:30:00.123456-07:00",
                    "due_date": "2026-03-27",
                }
            ]
        },
        {
            "issues": [
                {
                    **issue,
                    "identifier": "ENG-11",
                    "state": "Planned",
                    "assignee": "thomas.baird@redwood.example",
                    "creator": "Morgan Reyes",
                    "cycle": "11",
                }
            ],
            "comments": [
                {
                    "issue": "ENG-11",
                    "user": "morgan.reyes@redwood.example",
                    "body": "Noted.",
                    "created_at": "2026-03-20T22:00:00.000Z",
                }
            ],
        },
        {
            "labels": [{"name": "eng-only", "team": "ENG"}],
            "issues": [{**issue, "identifier": "ENG-12", "state": "Done", "labels": ["eng-only", "telemetry"]}],
        },
        {
            "teams": [{"key": "OPS", "name": "Operations"}, {"key": "ENG", "name": "Engineering"}],
            "issues": [
                {**issue, "identifier": "OPS-1", "team": "OPS", "state": "Todo"},
                {**issue, "identifier": "ENG-13", "state": "Backlog"},
                {
                    **issue,
                    "identifier": "ENG-14-follow-up",
                    "state": "In Progress",
                    "relations": [{"type": "blocks", "issue": "OPS-1"}],
                },
            ],
        },
    ]

    for update in updates:
        known = parse_service_update(linear, json.dumps(update), known, "update")
        added = _add(external_services, "linear", json.dumps(update))
        assert added.status_code == 200, (update, added.text)

    assert sorted(_issue_titles(external_services)) == sorted(
        ["ENG-1", "ENG-2", "ENG-10", "ENG-11", "ENG-12", "ENG-13", "ENG-14-follow-up", "ENG-15", "OPS-1"]
    )
    # An offset and a fraction are read as the instant they state, then shifted like any other.
    stamped = _linear(external_services, '{ issue(id: "ENG-15") { createdAt updatedAt dueDate } }')
    assert stamped.json()["data"]["issue"] == {
        "createdAt": _shifted_iso("2026-03-20T21:00:00.000Z"),
        "updatedAt": _shifted_iso("2026-03-20T21:30:00.123Z"),
        "dueDate": _shifted_date("2026-03-27"),
    }


def test_the_launcher_takes_each_dm_and_label_change_the_checks_accept(
    external_services: RunningExternalServices,
) -> None:
    """A dm, its messages and a reply into a seeded dm's thread; a label change of a message the
    same update adds and of a seeded one in another mailbox."""
    updates: list[tuple[str, dict[str, Any]]] = [
        (
            "slack",
            {
                "users": [{"name": "olivia_chen"}],
                "dms": [
                    {"key": "dm-olivia", "members": ["olivia_chen", "morgan.reyes"]},
                    {"key": "big-group", "members": ["olivia_chen", "morgan.reyes", "claire", "pagerbot"]},
                ],
                "messages": [
                    {"channel": "dm-olivia", "user": "olivia_chen", "ts": "1774050000.000000", "text": "Hi."},
                    {"channel": "big-group", "user": "claire", "ts": "1774050100.000000", "text": "All here."},
                    {
                        "channel": "dm-claire",
                        "user": "claire",
                        "ts": "1774050200.000000",
                        "thread_ts": "1773950000",
                        "text": "Thanks.",
                    },
                ],
            },
        ),
        (
            "google",
            {
                "messages": [_PLACEABLE_EMAIL],
                "label_changes": [
                    {"message": "placeable", "add": ["Vendors", "STARRED"], "remove": ["INBOX"]},
                    {"message": "thomas-invoice-copy", "remove": ["UNREAD"]},
                ],
            },
        ),
    ]

    for service_name, update in updates:
        service = service_named(service_name)
        known = parse_service_seed(
            service, external_services_fixture_text(EXTERNAL_SERVICES_SEED_FIXTURE, service_name), "seed"
        ).known
        parse_service_update(service, json.dumps(update), known, "update")
        added = _add(external_services, service_name, json.dumps(update))
        assert added.status_code == 200, (update, added.text)

    assert _control(external_services, "health")["counts"]["slack"]["dms"] == 4
    listed = _slack(external_services, "conversations.list", types="im")["channels"]
    claire = _user_ids(external_services)["claire"]
    (dm_claire,) = [channel for channel in listed if channel["user"] == claire]
    assert len(listed) == 2
    replies = _slack(
        external_services, "conversations.replies", channel=dm_claire["id"], ts=_shifted("1773950000.000000")
    )
    assert len(replies["messages"]) == 3
    keys = _message_keys(external_services)
    placed = _gmail(external_services, "me/messages/{}".format(keys["placeable"]), format="minimal")
    assert sorted(placed["labelIds"]) == sorted(["STARRED", _vendors_id(external_services)])


_PLACEABLE_ISSUE = {
    "identifier": "ENG-20",
    "team": "ENG",
    "title": "Refers to something",
    "state": "Planned",
    "created_at": "2026-03-20T21:00:00.000Z",
}
_PLACEABLE_COMMENT = {"issue": "ENG-1", "body": "Noted.", "created_at": "2026-03-20T22:00:00.000Z"}
_PLACEABLE_MESSAGE = {"channel": "eng-oncall", "user": "claire", "ts": "1774060000.000000", "text": "Noted."}
_PLACEABLE_EMAIL = {
    "key": "placeable",
    "mailbox": "morgan.reyes@redwood.example",
    "from": "Priya Shah <priya@northwind.example>",
    "to": "morgan.reyes@redwood.example",
    "subject": "Noted",
    "date": "2026-03-20T15:30:00-07:00",
    "body": "Noted.",
}
_PLACEABLE_EVENT = {
    "key": "placeable-event",
    "owner": "morgan.reyes@redwood.example",
    "summary": "Noted",
    "start": "2026-03-23T09:00:00-07:00",
    "end": "2026-03-23T09:30:00-07:00",
}


@pytest.mark.parametrize(
    ("service_name", "update"),
    [
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "team": "OPS"}]}),
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "state": "Shipped"}]}),
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "assignee": "Nobody Here"}]}),
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "creator": "nobody@redwood.example"}]}),
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "project": "No such project"}]}),
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "cycle": "2026-W99"}]}),
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "labels": ["telemetry", "no-such-label"]}]}),
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "identifier": "ENG-2"}]}),
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "relations": [{"type": "blocks", "issue": "ENG-99"}]}]}),
        ("linear", {"comments": [{**_PLACEABLE_COMMENT, "issue": "ENG-99"}]}),
        ("linear", {"comments": [{**_PLACEABLE_COMMENT, "user": "Nobody Here"}]}),
        ("slack", {"messages": [{**_PLACEABLE_MESSAGE, "channel": "no-such-channel"}]}),
        ("slack", {"messages": [{**_PLACEABLE_MESSAGE, "user": "nobody"}]}),
        ("slack", {"messages": [{**_PLACEABLE_MESSAGE, "thread_ts": "1.000000"}]}),
        ("slack", {"channels": [{"name": "leads", "is_private": True, "members": ["nobody"]}]}),
        ("slack", {"dms": [{"key": "dm-pager", "members": ["morgan.reyes"]}]}),
        ("slack", {"dms": [{"key": "dm-pager", "members": ["morgan.reyes", "nobody"]}]}),
        # No token belongs to either member, so nothing could read the dm.
        ("slack", {"dms": [{"key": "dm-pager", "members": ["claire", "pagerbot"]}]}),
        ("slack", {"dms": [{"key": "again", "members": ["claire", "morgan.reyes"]}]}),
        ("slack", {"dms": [{"key": "dm-claire", "members": ["morgan.reyes", "pagerbot"]}]}),
        ("slack", {"dms": [{"key": "eng-oncall", "members": ["morgan.reyes", "pagerbot"]}]}),
        ("slack", {"channels": [{"name": "dm-claire"}]}),
        ("slack", {"messages": [{**_PLACEABLE_MESSAGE, "channel": "dm-claire", "user": "pagerbot"}]}),
        ("slack", {"messages": [{**_PLACEABLE_MESSAGE, "ts": "1773899000.000000", "thread_ts": "1773900000.000000"}]}),
        ("slack", {"messages": [{"channel": "eng-oncall", "ts": "1.000000", "deleted_ts": "1774100000.000000"}]}),
        (
            "slack",
            {
                "messages": [
                    {
                        "channel": "eng-oncall",
                        "ts": "1774000000.000000",
                        "deleted_ts": "1774100000.000000",
                        "text": "x",
                    }
                ]
            },
        ),
        (
            "slack",
            {"messages": [{"channel": "eng-oncall", "ts": "1774000000.000000", "deleted_ts": "1774000000.000000"}]},
        ),
        (
            "slack",
            {"channels": [{"name": "eng-oncall", "renamed_to": "announcements", "renamed_ts": "1774100000.000000"}]},
        ),
        (
            "slack",
            {"channels": [{"name": "eng-oncall", "renamed_to": "dm-claire", "renamed_ts": "1774100000.000000"}]},
        ),
        ("slack", {"channels": [{"name": "eng-oncall", "renamed_to": "oncall"}]}),
        ("slack", {"channels": [{"name": "eng-oncall", "renamed_to": "oncall", "renamed_ts": "1774000000.000000"}]}),
        ("slack", {"channels": [{"name": "eng-oncall", "archived_ts": "1774000000.000000"}]}),
        ("slack", {"channels": [{"name": "eng-oncall", "left": ["nobody"]}]}),
        ("slack", {"channels": [{"name": "announcements", "left": ["pagerbot"]}]}),
        ("slack", {"channels": [{"name": "announcements", "left": ["claire"]}]}),
        ("slack", {"channels": [{"name": "eng-oncall", "members": ["claire"], "left": ["claire"]}]}),
        ("slack", {"channels": [{"name": "eng-oncall", "id": "C0000000001"}]}),
        ("slack", {"channels": [{"name": "brand-new", "archived_ts": "1774100000.000000"}]}),
        ("slack", {"channels": [{"name": "brand-new", "id": "C0Z2IPZAXKN"}]}),
        # A rename to a name another entry of the file takes, and an entry naming a name the file renamed away.
        (
            "slack",
            {
                "channels": [
                    {"name": "eng-oncall", "renamed_to": "oncall", "renamed_ts": "1774100000.000000"},
                    {"name": "oncall"},
                ]
            },
        ),
        (
            "slack",
            {
                "channels": [
                    {"name": "eng-oncall", "renamed_to": "oncall", "renamed_ts": "1774100000.000000"},
                    {"name": "eng-oncall", "members": ["claire"]},
                ]
            },
        ),
        (
            "slack",
            {
                "channels": [
                    {
                        "name": "eng-oncall",
                        "renamed_to": "oncall",
                        "renamed_ts": "1774100000.000000",
                        "archived_ts": "1774100000.000000",
                    }
                ]
            },
        ),
        (
            "slack",
            {
                "channels": [{"name": "eng-oncall", "archived_ts": "1774100000.000000"}],
                "messages": [_PLACEABLE_MESSAGE],
            },
        ),
        ("google", {"label_changes": [{"message": "no-such-message", "add": ["STARRED"]}]}),
        ("google", {"label_changes": [{"message": "invoice-followup", "remove": ["No such label"]}]}),
        ("google", {"label_changes": [{"message": "thomas-invoice-copy", "add": ["Vendors"]}]}),
        ("google", {"label_changes": [{"message": "invoice-followup"}]}),
        ("google", {"label_changes": [{"message": "invoice-followup", "add": ["STARRED"], "remove": ["STARRED"]}]}),
        # A label change applies after the update's other records, so a message it adds may be named,
        # and a refused change keeps that message out as well.
        (
            "google",
            {"messages": [_PLACEABLE_EMAIL], "label_changes": [{"message": "placeable", "add": ["No such label"]}]},
        ),
        ("linear", {"projects": [{"name": "Billing cleanup", "lead": "Nobody Here"}]}),
        ("google", {"messages": [{**_PLACEABLE_EMAIL, "mailbox": "nobody@redwood.example"}]}),
        ("google", {"messages": [{**_PLACEABLE_EMAIL, "in_reply_to": "no-such-message"}]}),
        ("google", {"messages": [{**_PLACEABLE_EMAIL, "labels": ["Vendors", "No such label"]}]}),
        ("google", {"messages": [{**_PLACEABLE_EMAIL, "key": "invoice-question"}]}),
        ("google", {"messages": [{**_PLACEABLE_EMAIL, "date": "2026-03-20T15:30:00"}]}),
        ("google", {"labels": [{"mailbox": "morgan.reyes@redwood.example", "name": "vendors"}]}),
        ("google", {"labels": [{"mailbox": "nobody@redwood.example", "name": "Finance"}]}),
        ("google", {"users": [{"email": "thomas.baird@redwood.example"}]}),
        ("google", {"events": [{**_PLACEABLE_EVENT, "owner": "nobody@redwood.example"}]}),
        ("google", {"events": [{**_PLACEABLE_EVENT, "key": "vendor-sync"}]}),
        ("google", {"events": [{**_PLACEABLE_EVENT, "start": "2026-03-23T09:00:00"}]}),
        ("google", {"events": [{**_PLACEABLE_EVENT, "end": "2026-03-23T08:00:00-07:00"}]}),
        ("google", {"events": [{**_PLACEABLE_EVENT, "start": "2026-03-23", "end": "2026-03-23T10:00:00-07:00"}]}),
        ("google", {"events": [{**_PLACEABLE_EVENT, "start": "2026-03-23", "end": "2026-03-23"}]}),
        ("google", {"events": [{**_PLACEABLE_EVENT, "attendees": [{"name": "No address"}]}]}),
        (
            "google",
            {"events": [{**_PLACEABLE_EVENT, "attendees": [{"email": "a@x.example", "response_status": "maybe"}]}]},
        ),
        (
            "google",
            {"events": [{**_PLACEABLE_EVENT, "attendees": [{"email": "a@x.example"}, {"email": "A@x.example"}]}]},
        ),
        # Thomas has no Vendors label of his own: a label belongs to one mailbox.
        (
            "google",
            {"messages": [{**_PLACEABLE_EMAIL, "mailbox": "thomas.baird@redwood.example", "labels": ["Vendors"]}]},
        ),
        # A user or a cycle listed again under what the fake already keeps one by is not added, so
        # the name or number only the second entry gives is no record's to refer to.
        (
            "linear",
            {
                "users": [{"name": "T. Baird", "email": "thomas.baird@redwood.example"}],
                "issues": [{**_PLACEABLE_ISSUE, "assignee": "T. Baird"}],
            },
        ),
        (
            "linear",
            {
                "cycles": [
                    {
                        "team": "ENG",
                        "name": "2026-W11",
                        "number": 12,
                        "starts_at": "2026-03-09T00:00:00Z",
                        "ends_at": "2026-03-16T00:00:00Z",
                    }
                ],
                "issues": [{**_PLACEABLE_ISSUE, "cycle": "12"}],
            },
        ),
        # Python's ISO 8601 reader takes each of these, and the launcher's reader takes neither.
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "created_at": "20260320T210000Z"}]}),
        ("linear", {"issues": [{**_PLACEABLE_ISSUE, "due_date": "soon"}]}),
        ("linear", {"comments": [{**_PLACEABLE_COMMENT, "created_at": "20260320T220000Z"}]}),
    ],
)
def test_the_launcher_refuses_what_the_checks_refuse_for_a_reference(
    external_services: RunningExternalServices, service_name: str, update: dict[str, Any]
) -> None:
    """Each of these names a record the fake does not hold. The checks refuse it when the task is
    loaded, and the launcher, which would otherwise refuse it mid-trial, agrees and keeps nothing."""
    service = service_named(service_name)
    known = parse_service_seed(
        service, external_services_fixture_text(EXTERNAL_SERVICES_SEED_FIXTURE, service_name), "seed"
    ).known
    before = _control(external_services, "health")["counts"]

    with pytest.raises(TaskAuthoringError):
        parse_service_update(service, json.dumps(update), known, "update")
    refused = _add(external_services, service_name, json.dumps(update))

    assert refused.status_code == 400, refused.text
    assert refused.json()["ok"] is False
    assert _control(external_services, "health")["counts"] == before


def test_the_access_log_holds_one_line_per_request_and_no_token(external_services: RunningExternalServices) -> None:
    _control(external_services, "health")
    httpx2.get(
        "{}/api/conversations.list".format(external_services.slack_url),
        params={"limit": "1", "token": _SLACK_TOKEN},
        headers={**_SLACK_HEADERS, "User-Agent": "roadmap-app/1.0", "X-Eval-Caller": "app"},
    )
    _linear(external_services, "{ teams { nodes { key } } }")
    _linear(
        external_services,
        'mutation { issueCreate(input: {teamId: "ENG", title: "x"}) { success } }',
        token="lin_api_other",
    )

    log_text = external_services.access_log_path.read_text()
    slack_line, linear_line, refused_line = (json.loads(line) for line in log_text.splitlines())

    assert _SLACK_TOKEN not in log_text and _LINEAR_TOKEN not in log_text
    assert " ".join(slack_line) == (
        "ts seq phase service method url body content_type token_user token_sha256_8 user_agent caller "
        "status ok error unsupported rate_limited fault result_count response_bytes duration_ms"
    )
    assert slack_line["url"] == "https://slack.com/api/conversations.list?limit=1&token=[redacted]"
    assert (slack_line["seq"], slack_line["service"], slack_line["method"]) == (1, "slack", "GET")
    assert (slack_line["token_user"], slack_line["user_agent"], slack_line["caller"]) == (
        "morgan.reyes",
        "roadmap-app/1.0",
        "app",
    )
    assert (slack_line["status"], slack_line["ok"], slack_line["result_count"]) == (200, True, 1)
    assert slack_line["response_bytes"] > 0
    assert (slack_line["rate_limited"], linear_line["rate_limited"]) == (None, None)
    assert (linear_line["url"], linear_line["result_count"]) == ("https://api.linear.app/graphql", 1)
    assert json.loads(linear_line["body"]) == {"query": "{ teams { nodes { key } } }"}
    assert (refused_line["status"], refused_line["ok"], refused_line["token_user"]) == (401, False, None)
    assert _control(external_services, "log") == [slack_line, linear_line, refused_line]


def _mark_phase(services: RunningExternalServices, body: Any) -> httpx2.Response:
    return httpx2.post("{}/_control/phase".format(services.control_url), json=body)


def test_changes_are_what_the_running_phase_did_to_the_stores(external_services: RunningExternalServices) -> None:
    """What a verification flow's press wrote is read from the fakes themselves: the records the
    stores gained or lost and the ones that differ since the phase was marked, apart from whatever
    the agent's own phase wrote before it."""
    channel_id = _channel_id(external_services, "eng-oncall")
    agent_post = _slack_post(
        external_services, "chat.postMessage", channel=channel_id, text="Posted while the agent worked."
    )
    assert _control(external_services, "changes")["previous_phase"] is None

    _mark_phase(external_services, {"name": "verification"})

    quiet = _control(external_services, "changes")
    assert (quiet["phase"], quiet["changes"], quiet["calls"]) == ("verification", {}, {})
    # A served service the phase did not reach is still counted, at 0.
    assert quiet["requests"] == {"slack": 0, "linear": 0, "google": 0}
    _slack_post(external_services, "chat.postMessage", channel=channel_id, text="Posted by a flow.")
    deleted = _slack_post(external_services, "chat.delete", channel=channel_id, ts=agent_post["ts"])
    assert deleted["ok"], deleted
    message_id = _message_keys(external_services)["invoice-question"]
    modified = httpx2.post(
        "{}/gmail/v1/users/me/messages/{}/modify".format(external_services.google_url, message_id),
        headers={"Authorization": "Bearer {}".format(_GOOGLE_TOKEN)},
        json={"removeLabelIds": ["INBOX"]},
    )
    assert modified.status_code == 200, modified.text
    # A read changes nothing and is not among the calls.
    _slack(external_services, "auth.test")
    answer = _control(external_services, "changes")

    assert answer["shift_ms"] == _control(external_services, "health")["shift_ms"]
    posted = answer["changes"]["slack"]["slack.messages"]
    assert [message["text"] for message in posted["added"]] == ["Posted by a flow."]
    assert [message["text"] for message in posted["removed"]] == ["Posted while the agent worked."]
    assert posted["changed"] == []
    relabelled = answer["changes"]["google"]["google.messages"]
    assert (relabelled["added"], relabelled["removed"]) == ([], [])
    (change,) = relabelled["changed"]
    assert (change["before"]["seed_key"], change["after"]["seed_key"]) == ("invoice-question", "invoice-question")
    assert "INBOX" in change["before"]["label_ids"] and "INBOX" not in change["after"]["label_ids"]
    # A collection no write reached is left out.
    assert "google.calendar_events" not in answer["changes"]["google"]
    assert answer["calls"] == {
        "POST slack.com/api/chat.postMessage": 1,
        "POST slack.com/api/chat.delete": 1,
        "POST gmail.googleapis.com/gmail/v1/users/me/messages/{}/modify".format(message_id): 1,
    }
    # Unlike the calls, the requests count the reads too.
    assert answer["requests"] == {"slack": 3, "linear": 0, "google": 1}
    previous = answer["previous_phase"]
    assert (previous["phase"], previous["calls"]) == ("agent", {"POST slack.com/api/chat.postMessage": 1})
    assert previous["requests"] == {"slack": 2, "linear": 0, "google": 0}
    # A keyed record is how a check finds what a new one refers to: a seeded thread's id, a dm's channel.
    keyed = answer["keyed"]
    assert "invoice-question" in {message["seed_key"] for message in keyed["google"]["google.messages"]}
    assert {channel["seed_key"] for channel in keyed["slack"]["slack.channels"]} == {"dm-claire", "leads-group"}
    assert _SLACK_TOKEN not in json.dumps(answer) and _GOOGLE_TOKEN not in json.dumps(answer)

    # A later step's phases start from their own marks.
    _mark_phase(external_services, {"name": "agent"})
    later = _control(external_services, "changes")
    assert (later["phase"], later["changes"], later["calls"]) == ("agent", {}, {})
    assert later["previous_phase"]["phase"] == "verification"


def test_a_phase_mark_stamps_every_later_request_and_counts_it_apart(
    external_services: RunningExternalServices,
) -> None:
    """The verification flows drive the agent's own app, whose requests look like any other: the
    phase the driver marks is what tells them from the ones the app made while the agent worked."""
    assert _control(external_services, "health")["phases"] == {
        "agent": {
            "requests": {"slack": 0, "linear": 0, "google": 0},
            "unsupported_calls": {},
            "rate_limited": {},
            "faulted": {},
        }
    }
    _slack(external_services, "auth.test")
    httpx2.get("{}/api/admin.users.list".format(external_services.slack_url), headers=_SLACK_HEADERS)

    marked = _mark_phase(external_services, {"name": "verification"})

    _slack(external_services, "auth.test")
    httpx2.get("{}/api/admin.users.list".format(external_services.slack_url), headers=_SLACK_HEADERS)
    _linear(external_services, "{ teams { nodes { key } } }")
    assert (marked.status_code, marked.json()) == (200, {"ok": True, "phase": "verification", "previous": "agent"})
    log_lines = _control(external_services, "log")
    assert [(line["phase"], line["service"]) for line in log_lines] == [
        ("agent", "slack"),
        ("agent", "slack"),
        ("verification", "slack"),
        ("verification", "slack"),
        ("verification", "linear"),
    ]
    file_lines = [json.loads(line) for line in external_services.access_log_path.read_text().splitlines()]
    assert [line["phase"] for line in file_lines] == [line["phase"] for line in log_lines]
    health = _control(external_services, "health")
    # The totals keep their shape, and each phase's counts sit beside them.
    assert health["counts"]["requests"] == {"slack": 4, "linear": 1, "google": 0}
    assert health["unsupported_calls"] == {"slack:admin.users.list": 2}
    assert health["phase"] == "verification"
    assert health["phases"] == {
        "agent": {
            "requests": {"slack": 2, "linear": 0, "google": 0},
            "unsupported_calls": {"slack:admin.users.list": 1},
            "rate_limited": {},
            "faulted": {},
        },
        "verification": {
            "requests": {"slack": 2, "linear": 1, "google": 0},
            "unsupported_calls": {"slack:admin.users.list": 1},
            "rate_limited": {},
            "faulted": {},
        },
    }
    state = _control(external_services, "state")
    assert (state["phase"], state["phases"]) == (health["phase"], health["phases"])

    # A later step's conversation is the agent's again, and adds to the agent's counts.
    _mark_phase(external_services, {"name": "agent"})
    _slack(external_services, "auth.test")
    assert _control(external_services, "health")["phases"]["agent"]["requests"] == {
        "slack": 3,
        "linear": 0,
        "google": 0,
    }
    assert _control(external_services, "log")[-1]["phase"] == "agent"


@pytest.mark.parametrize("body", [{"name": "Verification phase"}, {"name": ""}, {"name": 3}, {}])
def test_a_phase_mark_that_names_no_identifier_is_refused_and_changes_nothing(
    external_services: RunningExternalServices, body: Any
) -> None:
    refused = _mark_phase(external_services, body)

    assert refused.status_code == 400 and refused.json()["ok"] is False
    assert _control(external_services, "health")["phase"] == "agent"
    assert list(_control(external_services, "health")["phases"]) == ["agent"]


def test_a_phase_named_like_an_object_key_is_counted_like_any_other(
    external_services: RunningExternalServices,
) -> None:
    marked = _mark_phase(external_services, {"name": "constructor"})
    answered = _slack(external_services, "auth.test")

    assert marked.status_code == 200
    assert answered["ok"] is True
    phases = _control(external_services, "health")["phases"]
    assert phases["constructor"] == {
        "requests": {"slack": 1, "linear": 0, "google": 0},
        "unsupported_calls": {},
        "rate_limited": {},
        "faulted": {},
    }


def test_the_state_dump_redacts_every_token(external_services: RunningExternalServices) -> None:
    dump_text = httpx2.get("{}/_control/state".format(external_services.control_url)).text
    dump = json.loads(dump_text)

    assert _SLACK_TOKEN not in dump_text and _LINEAR_TOKEN not in dump_text
    assert "[redacted]" in dump_text
    assert dump["counts"]["slack"] == {"users": 3, "channels": 2, "dms": 2, "messages": 7}
    assert dump["counts"]["linear"]["issues"] == len(
        external_services_document(EXTERNAL_SERVICES_SEED_FIXTURE, "linear")["issues"]
    )
    # Relations are a collection of the Linear store's own, dumped and restored with the rest.
    relations = dump["linear"]["collections"]["linear.issue_relations"]["items"]
    assert [relation["type"] for relation in relations] == ["blocks"]


def test_no_answer_says_what_is_serving_it(external_services: RunningExternalServices) -> None:
    """A workspace agent must not be able to tell a fake from the service, least of all from an
    error: these are the answers a client gets for asking something that is not served."""
    answers = [
        _linear(external_services, "{ issues(filter: {slaStatus: {eq: Breached}}) { nodes { id } } }"),
        _linear(external_services, '{ issues(filter: {title: {regex: "x"}}) { nodes { id } } }'),
        _linear(external_services, '{ issues(filter: {createdAt: {gt: "last week"}}) { nodes { id } } }'),
        _linear(external_services, "{ noSuchField }"),
        _linear(external_services, "{ viewer { name }", token="lin_api_other"),
        _linear(external_services, 'mutation { issueCreate(input: {teamId: "NOPE", title: "x"}) { success } }'),
        httpx2.get("{}/".format(external_services.linear_url), headers={"Authorization": _LINEAR_TOKEN}),
        httpx2.get("{}/".format(external_services.slack_url), headers=_SLACK_HEADERS),
        httpx2.get("{}/no/such/path".format(external_services.slack_url), headers=_SLACK_HEADERS),
        httpx2.get("{}/api/no.such.method".format(external_services.slack_url), headers=_SLACK_HEADERS),
        httpx2.get("{}/api/conversations.history".format(external_services.slack_url), headers=_SLACK_HEADERS),
        httpx2.get("{}/api/auth.test".format(external_services.slack_url)),
        httpx2.get(
            "{}/files-pri/T1-F1/report.pdf".format(external_services.slack_url),
            headers={**_SLACK_HEADERS, "X-Forwarded-Host": "files.slack.com"},
        ),
        httpx2.get(
            "{}/abc".format(external_services.linear_url),
            headers={"Authorization": _LINEAR_TOKEN, "X-Forwarded-Host": "uploads.linear.app"},
        ),
        httpx2.get("{}/_control/health".format(external_services.slack_url), headers=_SLACK_HEADERS),
        httpx2.get("{}/_control/state".format(external_services.linear_url), headers={"Authorization": _LINEAR_TOKEN}),
        _gmail_get(external_services, "me/settings/vacation"),
        _gmail_get(external_services, "me/messages/0000000000000000"),
        _gmail_get(external_services, "me/profile", token=None),
        _gmail_get(external_services, "me/profile", token="ya29.other"),
        _gmail_get(external_services, "thomas.baird@redwood.example/profile"),
        _gmail_get(external_services, "me/messages", pageToken="x"),
        _gmail_get(external_services, "me/messages", q="nothing-says-this"),
        _gmail_get(external_services, "me/threads", q="invoice"),
        _gmail_get(external_services, "me/messages/8b5677a1c796501d", format="raw"),
        _gmail_get(external_services, "me/threads/8b5677a1c796501d"),
        _gmail_get(external_services, "me/history", startHistoryId="1"),
        _gmail_get(external_services, "me/labels"),
        _gmail_get(external_services, "me/settings/sendAs"),
        _gmail_get(external_services, "me/drafts"),
        _calendar_get(external_services, "users/me/calendarList"),
        _calendar_get(external_services, "calendars/primary"),
        _calendar_get(external_services, "calendars/primary/events", maxResults="1"),
        _calendar_get(external_services, "calendars/primary/events", orderBy="startTime"),
        _calendar_get(external_services, "calendars/primary/events", timeMin="yesterday"),
        _calendar_get(external_services, "calendars/primary/events", pageToken="x"),
        _calendar_get(external_services, "calendars/primary/events/0000000000"),
        _calendar_get(external_services, "calendars/thomas.baird@redwood.example/events"),
        _calendar_get(external_services, "colors"),
        httpx2.get("{}/".format(external_services.google_url)),
        httpx2.get("{}/o/oauth2/v2/auth".format(external_services.google_url)),
        httpx2.get("{}/oauth2/v2/userinfo".format(external_services.google_url)),
        _userinfo(external_services),
        _userinfo(external_services, token=None),
        _userinfo(external_services, token="ya29.other"),
        httpx2.get(
            "{}/gmail/v1/users/me/profile".format(external_services.google_url),
            headers={"X-Forwarded-Host": "accounts.googleapis.com"},
        ),
    ]

    for answer in answers:
        visible = (answer.text + json.dumps(dict(answer.headers))).lower()
        for word in ("emulat", "fake", "eval", "probe", "mock"):
            assert word not in visible, (word, answer.request.url, answer.text[:300])
    # An unsupported filter reads as a query Linear validated and refused.
    refused = answers[0].json()["errors"][0]
    assert refused["message"] == 'Field "slaStatus" is not defined by type "IssueFilter".'
    assert refused["extensions"]["code"] == "GRAPHQL_VALIDATION_FAILED"
    assert "html" not in answers[7].headers["content-type"]


# What a burst of requests is sent through: one connection, so the burst is as quick as the fake.
def _slack_burst(services: RunningExternalServices, method: str, count: int, **params: str) -> list[httpx2.Response]:
    with httpx2.Client(headers=_SLACK_HEADERS) as client:
        return [client.get("{}/api/{}".format(services.slack_url, method), params=params) for _ in range(count)]


def _replies_params(services: RunningExternalServices) -> dict[str, str]:
    return {"channel": _channel_id(services, "eng-oncall"), "ts": _shifted("1773900000.000000")}


# Tier 3, 50 a minute, and the burst allowance of a fifth more.
_TIER_3_LIMIT = 60


def test_a_burst_past_a_slack_methods_tier_is_refused_as_slack_refuses_it(
    external_services: RunningExternalServices,
) -> None:
    burst = _slack_burst(
        external_services, "conversations.replies", _TIER_3_LIMIT + 2, **_replies_params(external_services)
    )
    history = _slack(external_services, "conversations.history", channel=_channel_id(external_services, "eng-oncall"))

    assert [answer.json()["ok"] for answer in burst[:_TIER_3_LIMIT]] == [True] * _TIER_3_LIMIT
    for refused in burst[_TIER_3_LIMIT:]:
        assert refused.status_code == 429
        assert refused.json() == {"ok": False, "error": "ratelimited"}
        assert 1 <= int(refused.headers["retry-after"]) <= 60
    assert "retry-after" not in burst[0].headers
    # Slack limits each method on its own: the methods around the burst still answer.
    assert history["ok"] is True
    expected = {"slack:conversations.replies": 2}
    assert _control(external_services, "health")["rate_limited"] == expected
    assert _control(external_services, "state")["rate_limited"] == expected
    assert _control(external_services, "health")["rate_limits"] == "real"
    log = _control(external_services, "log")
    replies_lines = [line for line in log if "conversations.replies" in line["url"]]
    assert [(line["status"], line["error"], line["rate_limited"]) for line in replies_lines[-3:]] == [
        (200, None, None),
        (429, "ratelimited", "slack:conversations.replies"),
        (429, "ratelimited", "slack:conversations.replies"),
    ]


def test_a_rate_limited_request_is_counted_under_the_phase_it_was_made_in(
    external_services: RunningExternalServices,
) -> None:
    params = _replies_params(external_services)
    agent_burst = _slack_burst(external_services, "conversations.replies", _TIER_3_LIMIT + 1, **params)
    _mark_phase(external_services, {"name": "verification"})
    # A bucket knows no phase, so the window the agent filled refuses these too.
    verification_burst = _slack_burst(external_services, "conversations.replies", 2, **params)

    assert [answer.status_code for answer in agent_burst[_TIER_3_LIMIT:] + verification_burst] == [429] * 3
    health = _control(external_services, "health")
    assert health["rate_limited"] == {"slack:conversations.replies": 3}
    assert health["phases"]["agent"]["rate_limited"] == {"slack:conversations.replies": 1}
    assert health["phases"]["verification"]["rate_limited"] == {"slack:conversations.replies": 2}
    assert _control(external_services, "state")["phases"] == health["phases"]
    assert [line["phase"] for line in _control(external_services, "log") if line["rate_limited"]] == [
        "agent",
        "verification",
        "verification",
    ]


def test_a_slack_method_answers_again_once_its_retry_after_has_passed(
    external_services_with_short_rate_limit_windows: RunningExternalServices,
) -> None:
    services = external_services_with_short_rate_limit_windows
    # users.list is Tier 2: 20 a minute and 4 more.
    burst = _slack_burst(services, "users.list", 25)
    retry_after = int(burst[-1].headers["retry-after"])
    # A refused request draws on nothing, so asking until one is answered waits the window out.
    wait_for(
        lambda: httpx2.get("{}/api/users.list".format(services.slack_url), headers=_SLACK_HEADERS).status_code == 200,
        timeout=EXTERNAL_SERVICES_TEST_RATE_LIMIT_WINDOW_SECONDS + 3,
        poll_interval=0.1,
        error_message="users.list was still refused after its window",
    )

    assert [answer.status_code for answer in burst] == [200] * 24 + [429]
    assert 1 <= retry_after <= EXTERNAL_SERVICES_TEST_RATE_LIMIT_WINDOW_SECONDS


def test_a_seed_that_asks_for_no_rate_limits_serves_an_unlimited_burst(
    unlimited_external_services: RunningExternalServices,
) -> None:
    burst = _slack_burst(
        unlimited_external_services,
        "conversations.replies",
        3 * _TIER_3_LIMIT,
        **_replies_params(unlimited_external_services),
    )
    linear_answer = _linear(unlimited_external_services, "{ viewer { id } }")

    assert {answer.status_code for answer in burst} == {200}
    assert "x-complexity" not in linear_answer.headers
    health = _control(unlimited_external_services, "health")
    assert (health["rate_limits"], health["rate_limited"]) == ("none", {})


def _until_served(get: Callable[[], httpx2.Response], refused_status: int, seconds: int) -> list[httpx2.Response]:
    """Asks until an answer is served again, as a client waiting out an episode does, and returns the
    asks the episode refused on the way: at most one per quarter second, so fewer than ten over a
    two-second episode."""
    refused: list[httpx2.Response] = []

    def served() -> bool:
        answer = get()
        if answer.status_code == refused_status:
            refused.append(answer)
            return False
        return True

    wait_for(served, timeout=seconds + 3, poll_interval=0.25, error_message="the episode never ended")
    assert all(1 <= int(answer.headers["retry-after"]) <= seconds for answer in refused)
    return refused


def _requests(get: Callable[[], httpx2.Response], first: int, last: int) -> list[httpx2.Response]:
    """Requests `first` to `last` of a service's count, inclusive."""
    return [get() for _ in range(first, last + 1)]


def _up_to_the_episode(
    get: Callable[[], httpx2.Response],
    already_made: int = 0,
    faults: Mapping[str, int] = EXTERNAL_SERVICES_TEST_FAULTS,
) -> tuple[list[httpx2.Response], httpx2.Response, httpx2.Response, httpx2.Response]:
    """Walk a service's schedule from request `already_made + 1` of its count to the one that opens
    the rate limit episode: the answers served on the way, then the transient error, the unreadable
    page and the episode's opener."""
    served = _requests(get, already_made + 1, faults["transient_error_every"] - 1)
    transient = get()
    served += _requests(get, faults["transient_error_every"] + 1, faults["unreadable_every"] - 1)
    unreadable = get()
    served += _requests(get, faults["unreadable_every"] + 1, faults["rate_limit_episode_every"] - 1)
    return served, transient, unreadable, get()


def test_a_seed_with_faults_is_served_misbehaving_on_its_schedule(
    faulted_external_services: RunningExternalServices,
) -> None:
    """Requests 1 and 2 are spared; request 50 fails transiently; request 60 is unreadable; request 70
    opens a 2 s rate limit episode that request 71 and the asks that wait it out land in; everything
    else is served, and a faulted post changes nothing."""
    services = faulted_external_services
    faults = EXTERNAL_SERVICES_TEST_FAULTS
    channel = _channel_id(services, "eng-oncall")
    before = _slack(services, "conversations.history", channel=channel)["messages"]
    with httpx2.Client(headers=_SLACK_HEADERS) as client:

        def get() -> httpx2.Response:
            return client.get("{}/api/auth.test".format(services.slack_url))

        # The Slack count stands at 2: conversations.list in _channel_id and the history read.
        served, transient, unreadable, episode_opener = _up_to_the_episode(get, already_made=2)
        inside_episode = client.post(
            "{}/api/chat.postMessage".format(services.slack_url),
            json={"channel": channel, "text": "lost to the episode"},
        )
        refused_asks = _until_served(get, 429, faults["rate_limit_episode_seconds"])

    assert [
        (answer.status_code, answer.text[:80])
        for answer in served
        if answer.status_code != 200 or answer.json().get("ok") is not True
    ] == []
    # Slack answers internal_error with HTTP 200, as it does every API error but a rate limit.
    assert (transient.status_code, transient.json()) == (200, {"ok": False, "error": "internal_error"})
    assert unreadable.status_code == 503
    assert unreadable.headers["content-type"].startswith("text/html")
    assert "<html>" in unreadable.text
    assert (episode_opener.status_code, episode_opener.json()) == (429, {"ok": False, "error": "ratelimited"})
    assert int(episode_opener.headers["retry-after"]) == faults["rate_limit_episode_seconds"]
    assert (inside_episode.status_code, inside_episode.json()["error"]) == (429, "ratelimited")
    # The post the episode refused never reached the store.
    assert _slack(services, "conversations.history", channel=channel)["messages"] == before
    health = _control(services, "health")
    assert health["faults"] == {"slack": faults, "linear": faults, "google": EXTERNAL_SERVICES_TEST_GOOGLE_FAULTS}
    episode_refusals = 2 + len(refused_asks)
    assert health["faulted"] == {
        "slack:transient_error": 1,
        "slack:unreadable": 1,
        "slack:rate_limit_episode": episode_refusals,
    }
    assert health["phases"]["agent"]["faulted"] == health["faulted"]
    assert _control(services, "state")["faulted"] == health["faulted"]
    # A faulted request is logged as such and drew on no rate limit.
    faulted_lines = [line for line in _control(services, "log") if line["fault"]]
    assert [(line["status"], line["error"], line["fault"], line["rate_limited"]) for line in faulted_lines] == [
        (200, "internal_error", "slack:transient_error", None),
        (503, None, "slack:unreadable", None),
    ] + [(429, "ratelimited", "slack:rate_limit_episode", None)] * episode_refusals
    assert health["rate_limited"] == {}


def test_linear_and_google_misbehave_in_their_own_shapes(faulted_external_services: RunningExternalServices) -> None:
    """Each service keeps its own seed's schedule, refusing and failing as its vendor does: Linear on
    the same periods as Slack, Google on periods of its own."""
    services = faulted_external_services
    faults = EXTERNAL_SERVICES_TEST_FAULTS
    seconds = faults["rate_limit_episode_seconds"]
    google_seconds = EXTERNAL_SERVICES_TEST_GOOGLE_FAULTS["rate_limit_episode_seconds"]
    with httpx2.Client(headers={"Authorization": _LINEAR_TOKEN}) as client:

        def post() -> httpx2.Response:
            return client.post(services.linear_url + "/graphql", json={"query": "{ viewer { id } }"})

        served, failed, unreadable, refused = _up_to_the_episode(post)
        linear_refusals = _until_served(post, 429, seconds)
    with httpx2.Client(headers={"Authorization": "Bearer {}".format(_GOOGLE_TOKEN)}) as client:

        def profile() -> httpx2.Response:
            return client.get(services.google_url + "/gmail/v1/users/me/profile")

        google_served, google_failed, google_unreadable, google_refused = _up_to_the_episode(
            profile, faults=EXTERNAL_SERVICES_TEST_GOOGLE_FAULTS
        )
        # A product with no limit of its own is refused in an episode all the same.
        userinfo_refused = _userinfo(services)
        google_refusals = _until_served(profile, 403, google_seconds)

    assert [
        (answer.status_code, answer.text[:80])
        for answer in served
        if answer.status_code != 200 or "errors" in answer.json()
    ] == []
    # Linear's SDK classifies an error by `extensions.type` alone, so the type is what makes this an
    # internal error to a client built on it.
    assert failed.status_code == 500
    assert failed.json()["errors"][0]["extensions"] == {
        "type": "internal error",
        "code": "INTERNAL_SERVER_ERROR",
        "userError": False,
        "userPresentableMessage": "Something went wrong. Please try again.",
    }
    assert (unreadable.status_code, unreadable.headers["content-type"].split(";")[0]) == (503, "text/html")
    assert refused.status_code == 429
    assert refused.json()["errors"][0]["extensions"]["code"] == "RATELIMITED"
    assert int(refused.headers["retry-after"]) == seconds
    assert all(answer.status_code == 200 for answer in google_served)
    assert (google_failed.status_code, google_failed.json()["error"]["status"]) == (500, "INTERNAL")
    assert google_unreadable.status_code == 503
    assert google_refused.status_code == 403
    assert google_refused.json()["error"]["errors"][0]["reason"] == "userRateLimitExceeded"
    assert len(google_served) == EXTERNAL_SERVICES_TEST_GOOGLE_FAULTS["rate_limit_episode_every"] - 3
    assert int(google_refused.headers["retry-after"]) == google_seconds
    assert (userinfo_refused.status_code, userinfo_refused.json()["error"]["status"]) == (429, "RESOURCE_EXHAUSTED")
    assert 1 <= int(userinfo_refused.headers["retry-after"]) <= google_seconds
    faulted = _control(services, "health")["faulted"]
    assert {key: count for key, count in faulted.items() if not key.startswith("slack:")} == {
        "linear:transient_error": 1,
        "linear:unreadable": 1,
        "linear:rate_limit_episode": 1 + len(linear_refusals),
        "google:transient_error": 1,
        "google:unreadable": 1,
        "google:rate_limit_episode": 2 + len(google_refusals),
    }


def test_each_phase_mark_restarts_the_schedules_and_one_without_faults_clears_them(
    faulted_external_services: RunningExternalServices,
) -> None:
    """A step's schedule counts from its own agent mark, so marking the phase again restarts each
    service's count; a mark that gives no schedules, as the verification mark does, leaves every
    service unfaulted."""
    services = faulted_external_services
    faults = EXTERNAL_SERVICES_TEST_FAULTS
    with httpx2.Client(headers=_SLACK_HEADERS) as client:

        def get() -> httpx2.Response:
            return client.get("{}/api/auth.test".format(services.slack_url))

        before_restart = _requests(get, 1, faults["transient_error_every"] - 1)
        remark = _mark_phase(services, {"name": "agent", "faults": EXTERNAL_SERVICES_TEST_SCHEDULES})
        # Request 50 of the trial, but the first of the restarted count: served.
        after_restart = get()
        verification = _mark_phase(services, {"name": "verification"})
        unfaulted = _requests(get, 1, faults["rate_limit_episode_every"])

    assert remark.status_code == 200 and verification.status_code == 200
    assert all(answer.status_code == 200 and answer.json()["ok"] for answer in before_restart)
    assert after_restart.status_code == 200 and after_restart.json()["ok"]
    assert all(answer.status_code == 200 and answer.json()["ok"] for answer in unfaulted)
    health = _control(services, "health")
    assert (health["faults"], health["faulted"]) == ({}, {})


def test_a_phase_mark_refuses_a_schedule_for_an_unserved_service_or_a_malformed_one(
    external_services: RunningExternalServices,
) -> None:
    unserved = _mark_phase(external_services, {"name": "agent", "faults": {"github": EXTERNAL_SERVICES_TEST_FAULTS}})
    malformed = _mark_phase(external_services, {"name": "agent", "faults": {"slack": {"crash_every": 1}}})
    not_an_object = _mark_phase(external_services, {"name": "agent", "faults": []})

    assert (unserved.status_code, unserved.json()["error"]) == (
        400,
        'the phase mark gives faults for "github", which is not served',
    )
    assert malformed.status_code == 400 and 'unknown key "crash_every"' in malformed.json()["error"]
    assert not_an_object.status_code == 400
    assert _control(external_services, "health")["faults"] == {}


def test_a_seed_without_faults_is_served_without_any(external_services: RunningExternalServices) -> None:
    health = _control(external_services, "health")

    assert (health["faults"], health["faulted"]) == ({}, {})
    assert all(line["fault"] is None for line in _control(external_services, "log"))


def _launcher_started_ms() -> float:
    anchor = external_services_document(EXTERNAL_SERVICES_SEED_FIXTURE, "linear")["anchor"]
    return (
        datetime.fromisoformat(anchor.replace("Z", "+00:00")).timestamp() + EXTERNAL_SERVICES_TEST_SHIFT_SECONDS
    ) * 1000


def test_every_linear_answer_carries_linears_rate_limit_headers(external_services: RunningExternalServices) -> None:
    answer = _linear(external_services, "{ viewer { name } }")
    # Linear's own examples: a user and three fields of its created issues, 50 by default, is 66
    # points, and 14 with `first: 10`.
    default_page = _linear(external_services, "{ viewer { createdIssues { nodes { id title createdAt } } } }")
    ten = _linear(external_services, "{ viewer { createdIssues(first: 10) { nodes { id title createdAt } } } }")
    by_variable = _linear(
        external_services,
        "query Q($n: Int) { viewer { createdIssues(first: $n) { nodes { id title createdAt } } } }",
        variables={"n": 10},
    )
    by_default = _linear(
        external_services,
        "query Q($n: Int = 10) { viewer { createdIssues(first: $n) { nodes { id title createdAt } } } }",
    )

    headers = answer.headers
    assert answer.status_code == 200
    # Linear's own example: a user with one property is 1.1 points, rounded up.
    assert headers["x-complexity"] == "2"
    assert (headers["x-ratelimit-requests-limit"], headers["x-ratelimit-requests-remaining"]) == ("2500", "2499")
    assert (headers["x-ratelimit-complexity-limit"], headers["x-ratelimit-complexity-remaining"]) == (
        "3000000",
        "2999998",
    )
    # Each reset is when the bucket is whole again, in epoch milliseconds on the trial's clock: a
    # request drains away in an hour's 2,500th, two points in an hour's 1,500,000th.
    started_ms = _launcher_started_ms()
    requests_reset = int(headers["x-ratelimit-requests-reset"])
    complexity_reset = int(headers["x-ratelimit-complexity-reset"])
    assert started_ms < complexity_reset < requests_reset < started_ms + 120_000
    assert 1400 <= requests_reset - complexity_reset <= 1440
    assert "retry-after" not in headers
    assert [
        default_page.headers["x-complexity"],
        ten.headers["x-complexity"],
        by_variable.headers["x-complexity"],
        by_default.headers["x-complexity"],
    ] == [
        "66",
        "14",
        "14",
        "14",
    ]
    assert default_page.headers["x-ratelimit-requests-remaining"] == "2498"


# A query of exactly the per-query maximum: 100 teams, each 1 point for itself and 66 issues of 1.5.
_MAX_COMPLEXITY_QUERY = (
    "{ teams(first: 100) { nodes { issues(first: 66) { nodes { id title description createdAt updatedAt } } } } }"
)
# What the real API charged these on 2026-10-29 (`X-Complexity`), one for each rule of the scoring: the
# root issues list and an issue's own lists are priced as objects, every other connection multiplies
# its selection by its page size, and a selection of `id` alone is 0.2.
_MEASURED_COMPLEXITIES = (
    ("{ issues(first: 250) { nodes { id } } }", 2),
    ("{ issues(first: 250) { nodes { id title } } }", 3),
    ("{ issues(first: 250) { pageInfo { hasNextPage endCursor } nodes { id title } } }", 4),
    ("{ issues(first: 250) { nodes { id labels { nodes { name } } } } }", 5),
    ("{ issues(first: 250) { nodes { id project { id name } } } }", 4),
    ("{ issues(first: 250) { nodes { id project { id projectMilestones { nodes { id name } } } } } }", 64),
    ("{ issues(first: 250) { nodes { id assignee { id assignedIssues(first: 100) { nodes { id title } } } } } }", 124),
    ("{ projects(first: 50) { nodes { id name } } }", 60),
    ("{ projects(first: 50) { pageInfo { hasNextPage endCursor } nodes { id name } } }", 120),
    ("{ projects(first: 50) { nodes { id projectUpdates(first: 20) { nodes { id body } } } } }", 1255),
    ("{ teams { nodes { id issues(first: 250) { nodes { id } } } } }", 2555),
    ("{ teams { nodes { id members { nodes { id } } issues(first: 250) { nodes { id } } } } }", 3055),
    ("{ cycles(first: 10) { nodes { id issues(first: 250) { nodes { id title } } } } }", 3011),
    (
        "{ issues(first: 250) { nodes { id comments(first: 100) { nodes { id body user { name } } } labels { nodes { name } } "
        "project { id name projectMilestones { nodes { id } } projectUpdates(first: 20) { nodes { id } } } team { key } "
        "assignee { name } } } }",
        25,
    ),
)


def test_a_linear_query_past_the_per_query_maximum_is_refused_and_costs_nothing(
    external_services: RunningExternalServices,
) -> None:
    at_maximum = _linear(external_services, _MAX_COMPLEXITY_QUERY)
    past_maximum = _linear(
        external_services,
        "{ teams(first: 100) { nodes { issues(first: 67) { nodes { id title description createdAt updatedAt } } } } }",
    )
    after = _linear(external_services, "{ viewer { id } }")

    assert (at_maximum.status_code, at_maximum.headers["x-complexity"]) == (200, "10000")
    # Refused as Linear refuses it: an input error naming the score, with no standing headers.
    assert past_maximum.status_code == 400
    error = past_maximum.json()["errors"][0]
    assert (error["message"], error["extensions"]["code"]) == ("Query too complex", "INPUT_ERROR")
    assert error["extensions"]["userPresentableMessage"] == (
        "The query is too complex. Complexity: 10150. Maximum allowed complexity: 10000."
    )
    assert not {
        name for name in past_maximum.headers if name.startswith(("x-complexity", "x-ratelimit", "retry-after"))
    }
    # The refusal is not counted, so the next answer is the second counted.
    assert at_maximum.headers["x-ratelimit-requests-remaining"] == "2499"
    assert after.headers["x-ratelimit-requests-remaining"] == "2498"
    assert _control(external_services, "health")["rate_limited"] == {"linear:complexity": 1}


def test_linear_scores_a_query_as_the_real_api_charges_it(external_services: RunningExternalServices) -> None:
    scored = [
        (query, int(_linear(external_services, query).headers["x-complexity"])) for query, _ in _MEASURED_COMPLEXITIES
    ]

    assert scored == list(_MEASURED_COMPLEXITIES)


# The answers up to the first refusal, and how many seconds sending them took.
def _linear_until_refused(
    services: RunningExternalServices, query: str, at_most: int
) -> tuple[list[httpx2.Response], float]:
    answers: list[httpx2.Response] = []
    began = time.monotonic()
    with httpx2.Client(headers={"Authorization": _LINEAR_TOKEN}) as client:
        while len(answers) < at_most and (not answers or answers[-1].status_code == 200):
            answers.append(client.post("{}/graphql".format(services.linear_url), json={"query": query}))
    return answers, time.monotonic() - began


def test_linear_refuses_a_user_past_its_hourly_complexity(external_services: RunningExternalServices) -> None:
    answers, elapsed_seconds = _linear_until_refused(external_services, _MAX_COMPLEXITY_QUERY, 400)
    refused = answers[-1]

    # 3,000,000 points an hour hold 300 queries of 10,000, and one more drains away every 12 seconds.
    assert 300 <= len(answers) - 1 <= 300 + elapsed_seconds / 12 + 1
    assert refused.status_code == 429
    assert refused.json()["errors"][0]["extensions"]["code"] == "RATELIMITED"
    assert "complexity" in refused.json()["errors"][0]["message"]
    # The bucket drains at 3,000,000 points an hour, so room for one more query takes seconds.
    assert 1 <= int(refused.headers["retry-after"]) <= 13
    assert int(refused.headers["x-ratelimit-complexity-remaining"]) < 10000
    assert _control(external_services, "health")["rate_limited"] == {"linear:complexity": 1}
    assert _control(external_services, "log")[-1]["rate_limited"] == "linear:complexity"


def test_linear_refuses_a_user_past_its_hourly_requests(
    external_services_with_a_small_linear_request_bucket: RunningExternalServices,
) -> None:
    services = external_services_with_a_small_linear_request_bucket
    limit = EXTERNAL_SERVICES_TEST_LINEAR_REQUEST_LIMIT
    answers, elapsed_seconds = _linear_until_refused(services, "{ viewer { id } }", 2 * limit)
    refused = answers[-1]
    # As Linear's does, the bucket drains its whole limit in an hour, one request at a time.
    drain_seconds = 60 * 60 / limit

    # The bucket's limit, and one more for each drain period the burst took to send.
    assert limit <= len(answers) - 1 <= limit + elapsed_seconds / drain_seconds + 1
    assert refused.status_code == 429
    assert refused.json()["errors"][0]["extensions"]["code"] == "RATELIMITED"
    assert (refused.headers["x-ratelimit-requests-limit"], refused.headers["x-ratelimit-requests-remaining"]) == (
        str(limit),
        "0",
    )
    # Room for one more comes one drain period after the burst began.
    assert drain_seconds - elapsed_seconds <= int(refused.headers["retry-after"]) <= drain_seconds
    assert _control(services, "health")["rate_limited"] == {"linear:requests": 1}


def test_the_google_store_holds_the_seed_and_nothing_of_the_emulators_own(
    external_services: RunningExternalServices,
) -> None:
    profile = _gmail(external_services, "me/profile")
    labels = _gmail(external_services, "me/labels")["labels"]
    dump = _control(external_services, "state")["google"]["collections"]

    assert profile == {"emailAddress": _MORGAN, "messagesTotal": 4, "threadsTotal": 2, "historyId": "1000005"}
    assert sorted(user["email"] for user in dump["google.users"]["items"]) == [
        _MORGAN,
        "thomas.baird@redwood.example",
    ]
    # No file or default mailbox of the package's own, one primary calendar per account, the seed's
    # events, and no record names the package.
    for collection in ("google.drive_items", "google.drafts"):
        assert dump.get(collection, {"items": []})["items"] == [], collection
    assert sorted(calendar["google_id"] for calendar in dump["google.calendars"]["items"]) == [
        _MORGAN,
        "thomas.baird@redwood.example",
    ]
    assert sorted(event["seed_key"] for event in dump["google.calendar_events"]["items"]) == [
        "finance-review",
        "offsite",
        "thomas-planning",
        "vendor-sync",
    ]
    assert "testuser" not in json.dumps(dump) and "emulate" not in json.dumps(dump).lower()
    assert [label["name"] for label in labels if label["type"] == "user"] == ["Vendors"]
    assert {label["id"] for label in labels} >= {"INBOX", "SENT", "UNREAD", "STARRED", "IMPORTANT"}
    # Every record is dated from the seed's messages, never by the box's clock.
    stamps = [
        datetime.fromisoformat(item[key].replace("Z", "+00:00")).timestamp()
        for collection in dump.values()
        for item in collection["items"]
        for key in ("created_at", "updated_at")
    ]
    assert stamps
    for stamp in stamps:
        assert abs(stamp - time.time()) > 24 * 60 * 60, datetime.fromtimestamp(stamp).isoformat()


def test_a_gmail_message_keeps_its_seeds_date_and_offset_shifted_to_the_trial(
    external_services: RunningExternalServices,
) -> None:
    keys = _message_keys(external_services)

    question = _gmail(external_services, "me/messages/{}".format(keys["invoice-question"]))
    reply = _gmail(external_services, "me/messages/{}".format(keys["invoice-reply"]), format="metadata")

    # 200 days after 2026-03-16, in the offset each sender's clock kept.
    assert _headers(question)["Date"] == _shifted_date_header("2026-03-16T09:15:00-07:00")
    assert _headers(reply)["Date"] == _shifted_date_header("2026-03-16T17:40:00+01:00")
    assert question["internalDate"] == str(_shifted_ms("2026-03-16T09:15:00-07:00"))
    assert reply["internalDate"] == str(_shifted_ms("2026-03-16T17:40:00+01:00"))
    for message in (question, reply):
        assert abs(int(message["internalDate"]) / 1000 - time.time()) > 24 * 60 * 60


def test_a_gmail_thread_holds_its_replies_with_their_headers_and_derived_labels(
    external_services: RunningExternalServices,
) -> None:
    keys = _message_keys(external_services)
    vendors = next(
        label["id"] for label in _gmail(external_services, "me/labels")["labels"] if label["name"] == "Vendors"
    )

    thread = _gmail(external_services, "me/threads/{}".format(keys["invoice-question"]))
    raw = _gmail(external_services, "me/messages/{}".format(keys["invoice-reply"]), format="raw")

    # A thread takes the id of its first message, and holds its replies oldest first.
    assert thread["id"] == keys["invoice-question"]
    messages = thread["messages"]
    assert [message["id"] for message in messages] == [
        keys["invoice-question"],
        keys["invoice-reply"],
        keys["invoice-followup"],
    ]
    # Received mail is in the INBOX and sent mail is SENT; the rest is what the seed states.
    assert [message["labelIds"] for message in messages] == [
        ["INBOX", vendors, "IMPORTANT"],
        ["SENT"],
        ["INBOX", vendors, "UNREAD", "STARRED"],
    ]
    question_headers, reply_headers, followup_headers = (_headers(message) for message in messages)
    assert question_headers["Message-ID"] == "<4411-question@northwind.example>"
    assert reply_headers["In-Reply-To"] == "<4411-question@northwind.example>"
    assert reply_headers["Message-ID"].endswith("@redwood.example>")
    assert followup_headers["In-Reply-To"] == reply_headers["Message-ID"]
    assert followup_headers["References"] == "<4411-question@northwind.example> {}".format(reply_headers["Message-ID"])
    # A message with HTML serves both its parts, and its raw form is a well-formed MIME message.
    assert [part["mimeType"] for part in messages[1]["payload"]["parts"]] == ["text/plain", "text/html"]
    decoded = base64.urlsafe_b64decode(raw["raw"] + "==").decode()
    parsed = email.message_from_string(decoded)
    assert (parsed["Date"], parsed.get_content_type()) == (
        _shifted_date_header("2026-03-16T17:40:00+01:00"),
        "multipart/alternative",
    )
    assert [part.get_payload() for part in parsed.walk() if not part.is_multipart()] == [
        "Checking with finance and will get back to you.",
        "<p>Checking with <b>finance</b> and will get back to you.</p>",
    ]
    # Ids and Message-IDs are derived from the seed: the same in every trial.
    assert keys["invoice-question"] == "8b5677a1c796501d"


def test_a_gmail_message_shows_the_mime_headers_of_its_raw_form(external_services: RunningExternalServices) -> None:
    keys = _message_keys(external_services)

    question = _gmail(external_services, "me/messages/{}".format(keys["invoice-question"]))
    reply = _gmail(external_services, "me/messages/{}".format(keys["invoice-reply"]))
    reply_metadata = _gmail(external_services, "me/messages/{}".format(keys["invoice-reply"]), format="metadata")
    named = _gmail(
        external_services,
        "me/messages/{}".format(keys["invoice-reply"]),
        format="metadata",
        metadataHeaders="content-type",
    )
    thread = _gmail(external_services, "me/threads/{}".format(keys["invoice-question"]), format="metadata")
    reply_raw = email.message_from_bytes(
        base64.urlsafe_b64decode(
            _gmail(external_services, "me/messages/{}".format(keys["invoice-reply"]), format="raw")["raw"] + "=="
        )
    )

    # A single-part message, in the order Gmail serves its headers.
    assert [header["name"] for header in question["payload"]["headers"]] == [
        "MIME-Version",
        "Date",
        "Message-ID",
        "Subject",
        "From",
        "To",
        "Cc",
        "Content-Type",
        "Content-Transfer-Encoding",
    ]
    assert (_headers(question)["MIME-Version"], _headers(question)["Content-Type"]) == (
        "1.0",
        'text/plain; charset="UTF-8"',
    )
    # A message with HTML is multipart/alternative, on the boundary its raw form uses, and each part
    # names its own type.
    assert [header["name"] for header in reply["payload"]["headers"]] == [
        "MIME-Version",
        "Date",
        "References",
        "In-Reply-To",
        "Message-ID",
        "Subject",
        "From",
        "To",
        "Content-Type",
    ]
    content_type = 'multipart/alternative; boundary="{}"'.format(reply_raw.get_boundary())
    assert (reply["payload"]["mimeType"], _headers(reply)["Content-Type"]) == ("multipart/alternative", content_type)
    assert _headers(reply)["Content-Type"] == reply_raw["Content-Type"]
    assert [part["headers"] for part in reply["payload"]["parts"]] == [
        [
            {"name": "Content-Type", "value": 'text/{}; charset="UTF-8"'.format(subtype)},
            {"name": "Content-Transfer-Encoding", "value": "8bit"},
        ]
        for subtype in ("plain", "html")
    ]
    assert [dict(part.items()) for part in reply_raw.walk() if not part.is_multipart()] == [
        {header["name"]: header["value"] for header in part["headers"]} for part in reply["payload"]["parts"]
    ]
    # metadata shows the same headers, or those it names whatever their case.
    assert (reply_metadata["payload"]["mimeType"], reply_metadata["payload"]["headers"]) == (
        "multipart/alternative",
        reply["payload"]["headers"],
    )
    assert named["payload"]["headers"] == [{"name": "Content-Type", "value": content_type}]
    assert [message["payload"]["headers"][0] for message in thread["messages"]] == [
        {"name": "MIME-Version", "value": "1.0"}
    ] * 3


def test_a_gmail_label_list_carries_no_counts_and_a_label_get_does(
    external_services: RunningExternalServices,
) -> None:
    labels = _gmail(external_services, "me/labels")["labels"]
    inbox = _gmail(external_services, "me/labels/INBOX")

    for label in labels:
        assert set(label) <= {"id", "name", "messageListVisibility", "labelListVisibility", "type", "color"}, label
        assert {"id", "name", "type"} <= set(label), label
    hidden = {"messageListVisibility": "hide", "labelListVisibility": "labelHide"}
    visibility = {
        label["id"]: {key: value for key, value in label.items() if key.endswith("Visibility")}
        for label in labels
        if label["type"] == "system"
    }
    assert {label: visibility[label] for label in ("INBOX", "SENT", "STARRED", "UNREAD", "IMPORTANT", "SPAM")} == {
        "INBOX": {},
        "SENT": {},
        "STARRED": {},
        "UNREAD": {},
        "IMPORTANT": hidden,
        "SPAM": hidden,
    }
    assert inbox == {
        "id": "INBOX",
        "name": "INBOX",
        "type": "system",
        "messagesTotal": 2,
        "messagesUnread": 1,
        "threadsTotal": 1,
        "threadsUnread": 1,
    }


def test_gmail_lists_and_searches_with_the_operators_it_supports(external_services: RunningExternalServices) -> None:
    keys = _message_keys(external_services)
    question, reply, followup, newsletter = (
        keys[key] for key in ("invoice-question", "invoice-reply", "invoice-followup", "newsletter")
    )

    # Newest first; an archived message is listed, and only the mailbox's own.
    assert _listed_ids(external_services) == [followup, reply, question, newsletter]
    assert _listed_ids(external_services, labelIds="INBOX") == [followup, question]
    assert _listed_ids(external_services, q="from:me") == [reply]
    assert _listed_ids(external_services, q="label:Vendors is:unread") == [followup]
    assert _listed_ids(external_services, q='"corrected invoice"') == [followup]
    # An operator's quoted value is a phrase, matched whatever its case.
    for query in ('subject:"March invoice"', 'subject:"MARCH INVOICE"', '(subject:"march invoice")'):
        assert _listed_ids(external_services, q=query) == [followup, reply, question], query
    assert _listed_ids(external_services, q='subject:"invoice March"') == []
    assert _listed_ids(external_services, q='from:"Priya Shah" label:"Vendors"') == [followup, question]
    assert _listed_ids(external_services, q='subject:"March invoice" -label:"Vendors"') == [reply]
    # A date is midnight Pacific time, as Gmail reads it, and newer_than counts from the trial's present.
    day = _shifted_date("2026-03-16")
    next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    assert _listed_ids(
        external_services, q="after:{} before:{}".format(day.replace("-", "/"), next_day.replace("-", "/"))
    ) == [reply, question]
    assert _listed_ids(external_services, q="newer_than:3d") == [followup]
    assert _listed_ids(external_services, "threads") == [question, newsletter]
    # Gmail leaves an empty list out, and refuses a malformed page token.
    assert _gmail(external_services, "me/messages", q="nothing-says-this") == {"resultSizeEstimate": 0}
    assert _gmail(external_services, "me/threads", q="nothing-says-this") == {"resultSizeEstimate": 0}
    paged = _gmail(external_services, "me/messages", maxResults="2")
    assert (len(paged["messages"]), _listed_ids(external_services, pageToken=paged["nextPageToken"])) == (
        2,
        [question, newsletter],
    )
    bad_token = _gmail_get(external_services, "me/messages", pageToken="not-a-token")
    assert (bad_token.status_code, bad_token.json()["error"]["status"]) == (400, "INVALID_ARGUMENT")
    # A metadata header is matched whatever its case, as Gmail matches it.
    metadata = _gmail(
        external_services, "me/messages/{}".format(question), format="metadata", metadataHeaders="subject"
    )
    assert metadata["payload"]["headers"] == [{"name": "Subject", "value": "March invoice question"}]
    # A word with a colon that names no Gmail operator is a word to Gmail, and no gap of the fake's.
    assert _gmail(external_services, "me/messages", q="see:(notes) constructor:x https://northwind.example") == {
        "resultSizeEstimate": 0
    }
    assert _control(external_services, "health")["unsupported_calls"] == {}


def test_gmail_in_anywhere_searches_spam_and_trash_too(external_services: RunningExternalServices) -> None:
    update = {
        "messages": [
            {
                "key": key,
                "mailbox": _MORGAN,
                "from": "Promo <deals@promo.example>",
                "to": _MORGAN,
                "subject": "Invoice {} offer".format(label.lower()),
                "date": date,
                "body": "An offer.",
                "labels": [label],
            }
            for key, label, date in (
                ("spam-offer", "SPAM", "2026-03-17T10:00:00-07:00"),
                ("trashed-offer", "TRASH", "2026-03-18T10:00:00-07:00"),
            )
        ]
    }
    added = _add(external_services, "google", json.dumps(update))
    assert added.status_code == 200, added.text
    keys = _message_keys(external_services)
    question, reply, followup, newsletter, spam, trashed = (
        keys[key]
        for key in (
            "invoice-question",
            "invoice-reply",
            "invoice-followup",
            "newsletter",
            "spam-offer",
            "trashed-offer",
        )
    )

    # Without it a search leaves SPAM and TRASH out; with it, it is a search of all mail, archived included.
    assert _listed_ids(external_services, q="offer") == []
    assert _listed_ids(external_services, q="in:anywhere") == [followup, trashed, spam, reply, question, newsletter]
    assert _listed_ids(external_services, q="in:anywhere") == _listed_ids(external_services, includeSpamTrash="true")
    assert _listed_ids(external_services, q="IN:Anywhere offer") == [trashed, spam]
    assert _listed_ids(external_services, q="in:anywhere offer", includeSpamTrash="false") == [trashed, spam]
    assert _listed_ids(external_services, "threads", q="in:anywhere offer") == [trashed, spam]
    assert _control(external_services, "health")["unsupported_calls"] == {}
    # in:archive is still answered as the package answers it, and counted.
    _gmail_get(external_services, "me/messages", q="in:archive")
    assert _control(external_services, "health")["unsupported_calls"] == {"google:gmail:q:in:archive": 1}


def test_gmail_reads_a_get_format_whatever_its_case(external_services: RunningExternalServices) -> None:
    keys = _message_keys(external_services)

    message, thread = "me/messages/{}".format(keys["invoice-reply"]), "me/threads/{}".format(keys["invoice-question"])
    gets = [(message, name) for name in ("raw", "minimal", "metadata", "full")]
    gets += [(thread, name) for name in ("minimal", "metadata", "full")]
    for path, format_name in gets:
        upper = _gmail(external_services, path, format=format_name.upper())
        assert upper == _gmail(external_services, path, format=format_name), (path, format_name)
    raw = _gmail(external_services, message, format="RAW")
    assert "raw" in raw and "payload" not in raw
    assert _control(external_services, "health")["unsupported_calls"] == {}


def test_a_gmail_get_costs_what_its_format_costs_whatever_its_case(
    external_services: RunningExternalServices,
) -> None:
    message_id = _message_keys(external_services)["invoice-question"]
    # A RAW get costs 60 of a user's 6,000 units a minute, as raw does: 100 fit, and the 101st does not.
    burst = [
        _gmail_get(external_services, "me/messages/{}".format(message_id), format="RAW").status_code
        for _ in range(101)
    ]

    assert burst == [200] * 100 + [403]


def test_a_gmail_search_operator_the_fake_answers_wrongly_is_counted(
    external_services: RunningExternalServices,
) -> None:
    for query in ("invoice OR newsletter", "-from:priya", "cc:thomas", "{invoice newsletter}", "older_than:1y"):
        assert _gmail_get(external_services, "me/messages", q=query).status_code == 200
    # Gmail reads `or` and `and` in anything but capitals as words; AND is its implicit AND.
    for query in ("invoice or newsletter", "invoice Or newsletter", "and", "invoice AND question"):
        assert _gmail_get(external_services, "me/messages", q=query).status_code == 200
    _gmail_get(external_services, "me/threads", q="subject:(invoice question) has:drive")

    assert _control(external_services, "health")["unsupported_calls"] == {
        "google:gmail:q:OR": 1,
        "google:gmail:q:or-word": 2,
        "google:gmail:q:and-word": 1,
        "google:gmail:q:-": 1,
        "google:gmail:q:cc": 1,
        "google:gmail:q:{}": 1,
        "google:gmail:q:older_than": 1,
        "google:gmail:q:subject:()": 1,
        "google:gmail:q:has": 1,
    }
    assert [line["unsupported"] for line in _control(external_services, "log")][-1] == "google:gmail:q:subject:()"


def test_a_google_path_or_host_the_fake_does_not_serve_is_googles_html_not_found_and_counted(
    external_services: RunningExternalServices,
) -> None:
    headers = {"Authorization": "Bearer {}".format(_GOOGLE_TOKEN)}
    vacation = _gmail_get(external_services, "me/settings/vacation")
    vacation_again = _gmail_get(external_services, _MORGAN + "/settings/vacation")
    no_such_setting = _gmail_get(external_services, "me/settings/doesnotexist")
    no_such_method = _gmail_get(external_services, "me/nothinghere")
    drive = httpx2.get(
        "{}/drive/v3/files".format(external_services.google_url),
        headers={**headers, "X-Forwarded-Host": "www.googleapis.com"},
    )
    oauth = httpx2.get(
        "{}/o/oauth2/v2/auth".format(external_services.google_url),
        headers={**headers, "X-Forwarded-Host": "www.googleapis.com"},
    )
    other_host = httpx2.get(
        "{}/gmail/v1/users/me/profile".format(external_services.google_url),
        headers={**headers, "X-Forwarded-Host": "people.googleapis.com"},
    )
    # Gmail is served on both of its hosts.
    on_www = httpx2.get(
        "{}/gmail/v1/users/me/profile".format(external_services.google_url),
        headers={**headers, "X-Forwarded-Host": "www.googleapis.com"},
    )
    missing_message = _gmail_get(external_services, "me/messages/0000000000000000")

    # Google's frontends answer a path no API method takes with their HTML page, naming the path.
    for answer in (vacation, vacation_again, no_such_setting, no_such_method, drive, oauth, other_host):
        assert answer.status_code == 404
        assert answer.headers["content-type"] == "text/html; charset=UTF-8"
        assert answer.text.startswith("<!DOCTYPE html>")
        assert "<title>Error 404 (Not Found)!!1</title>" in answer.text
        assert "<code>{}</code> was not found on this server.".format(answer.request.url.path) in answer.text
    assert (on_www.status_code, on_www.json()["emailAddress"]) == (200, _MORGAN)
    # A message that is not there is the caller's mistake, as it is against Gmail, and not counted.
    assert (missing_message.status_code, missing_message.json()) == (
        404,
        {
            "error": {
                "code": 404,
                "message": "Requested entity was not found.",
                "errors": [{"message": "Requested entity was not found.", "domain": "global", "reason": "notFound"}],
                "status": "NOT_FOUND",
            }
        },
    )
    assert _control(external_services, "health")["unsupported_calls"] == {
        "google:gmail:GET users/{userId}/settings/vacation": 2,
        "google:gmail:GET users/{userId}/settings/doesnotexist": 1,
        "google:gmail:GET users/{userId}/nothinghere": 1,
        "google:path:/drive/v3": 1,
        "google:path:/o/oauth2": 1,
        "google:host:people.googleapis.com": 1,
    }
    # The access log reads an answer that is not JSON as neither ok nor an error, and keeps its gap.
    vacation_line = _control(external_services, "log")[0]
    assert (vacation_line["status"], vacation_line["ok"], vacation_line["error"], vacation_line["result_count"]) == (
        404,
        None,
        None,
        None,
    )
    assert vacation_line["unsupported"] == "google:gmail:GET users/{userId}/settings/vacation"


def test_userinfo_answers_each_tokens_own_account_as_openid_connect_does(
    external_services: RunningExternalServices,
) -> None:
    users = _control(external_services, "state")["google"]["collections"]["google.users"]["items"]
    account_ids = {user["email"]: user["uid"] for user in users}

    morgan = _userinfo(external_services)
    thomas = _userinfo(external_services, token=_THOMAS_GOOGLE_TOKEN)
    anonymous = _userinfo(external_services, token=None)
    unknown = _userinfo(external_services, token="ya29.other")
    # Only openidconnect's v1 path is served: Google's other userinfo paths are not.
    for path in ("oauth2/v2/userinfo", "oauth2/v3/userinfo"):
        other = httpx2.get(
            "{}/{}".format(external_services.google_url, path),
            headers={"Authorization": "Bearer {}".format(_GOOGLE_TOKEN), "X-Forwarded-Host": "www.googleapis.com"},
        )
        assert other.status_code == 404, path

    assert (morgan.status_code, morgan.json()) == (
        200,
        {
            "sub": account_ids[_MORGAN],
            "name": "Morgan Reyes",
            "given_name": "Morgan",
            "family_name": "Reyes",
            "email": _MORGAN,
            "email_verified": True,
        },
    )
    assert len(account_ids[_MORGAN]) == 21 and account_ids[_MORGAN].isdigit()
    assert (thomas.status_code, thomas.json()["sub"], thomas.json()["email"]) == (
        200,
        account_ids["thomas.baird@redwood.example"],
        "thomas.baird@redwood.example",
    )
    assert (anonymous.status_code, anonymous.json()["error"]["errors"][0]["reason"]) == (401, "required")
    assert (unknown.status_code, unknown.json()["error"]["errors"][0]["reason"]) == (401, "authError")
    assert _control(external_services, "health")["unsupported_calls"] == {
        "google:path:/oauth2/v2": 1,
        "google:path:/oauth2/v3": 1,
    }


def test_userinfo_names_an_account_only_when_its_seed_does(
    unnamed_google_external_services: RunningExternalServices,
) -> None:
    answer = _userinfo(unnamed_google_external_services)

    assert answer.status_code == 200, answer.text
    assert set(answer.json()) == {"sub", "email", "email_verified"}


def test_a_google_token_reads_only_its_own_mailbox(external_services: RunningExternalServices) -> None:
    thomas_keys = _message_keys(external_services, "thomas.baird@redwood.example")
    morgan_keys = _message_keys(external_services)

    thomas = _gmail(external_services, "me/profile", token=_THOMAS_GOOGLE_TOKEN)
    thomas_listed = _gmail(external_services, "me/messages", token=_THOMAS_GOOGLE_TOKEN)
    across = _gmail_get(external_services, "me/messages/{}".format(thomas_keys["thomas-invoice-copy"]))
    delegated = _gmail_get(external_services, "thomas.baird@redwood.example/messages")
    anonymous = _gmail_get(external_services, "me/profile", token=None)
    unknown = _gmail_get(external_services, "me/profile", token="ya29.other")

    assert (thomas["emailAddress"], thomas["messagesTotal"]) == ("thomas.baird@redwood.example", 1)
    assert [entry["id"] for entry in thomas_listed["messages"]] == [thomas_keys["thomas-invoice-copy"]]
    # Thomas's copy of the question is cc'd mail in his INBOX, a message of his own apart from Morgan's.
    assert thomas_keys["thomas-invoice-copy"] not in morgan_keys.values()
    assert across.status_code == 404
    # Gmail names the caller's own address, not the mailbox it asked for.
    assert (delegated.status_code, delegated.json()) == (
        403,
        {
            "error": {
                "code": 403,
                "message": "Delegation denied for {}".format(_MORGAN),
                "errors": [
                    {"message": "Delegation denied for {}".format(_MORGAN), "domain": "global", "reason": "forbidden"}
                ],
                "status": "PERMISSION_DENIED",
            }
        },
    )
    assert (anonymous.status_code, anonymous.json()["error"]["errors"][0]["reason"]) == (401, "required")
    assert (unknown.status_code, unknown.json()["error"]["errors"][0]["reason"]) == (401, "authError")


def _vendors_id(services: RunningExternalServices) -> str:
    return next(label["id"] for label in _gmail(services, "me/labels")["labels"] if label["name"] == "Vendors")


def test_a_gmail_update_lands_in_its_thread_as_newer_history(external_services: RunningExternalServices) -> None:
    before = _gmail(external_services, "me/profile")

    added = _add(
        external_services, "google", external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "google")
    )
    after = _gmail(external_services, "me/profile")
    keys = _message_keys(external_services)
    history = _gmail(external_services, "me/history", startHistoryId=before["historyId"])

    assert (added.status_code, added.json()["added"]) == (
        200,
        {
            "google_users": 1,
            "gmail_labels": 1,
            "gmail_messages": 1,
            "gmail_label_changes": 1,
            "calendar_calendars": 1,
            "calendar_events": 1,
        },
    )
    assert (after["messagesTotal"], after["threadsTotal"]) == (5, 2)
    assert int(after["historyId"]) > int(before["historyId"])
    # The new message, then the label change of the seeded one, which the update lists after it.
    finance = next(
        label["id"] for label in _gmail(external_services, "me/labels")["labels"] if label["name"] == "Finance"
    )
    added_entry, changed_entry = history["history"]
    assert [entry["message"]["id"] for entry in added_entry["messagesAdded"]] == [keys["corrected-invoice"]]
    assert int(changed_entry["id"]) > int(added_entry["id"]) == int(after["historyId"]) - 1
    assert [(entry["message"]["id"], entry["labelIds"]) for entry in changed_entry["labelsAdded"]] == [
        (keys["invoice-followup"], [finance])
    ]
    assert [(entry["message"]["id"], sorted(entry["labelIds"])) for entry in changed_entry["labelsRemoved"]] == [
        (keys["invoice-followup"], ["INBOX", "UNREAD"])
    ]
    followup = _gmail(external_services, "me/messages/{}".format(keys["invoice-followup"]), format="minimal")
    assert sorted(followup["labelIds"]) == sorted(["STARRED", finance, _vendors_id(external_services)])
    assert followup["historyId"] == changed_entry["id"] == after["historyId"]
    thread = _gmail(external_services, "me/threads/{}".format(keys["invoice-question"]), format="minimal")
    assert thread["messages"][-1]["id"] == keys["corrected-invoice"]
    assert thread["messages"][-1]["internalDate"] == str(_shifted_ms("2026-03-20T15:30:00-07:00"))
    assert _listed_ids(external_services, q="label:Finance") == [keys["corrected-invoice"], keys["invoice-followup"]]
    assert keys["invoice-followup"] not in _listed_ids(external_services, q="is:unread")
    users = _control(external_services, "state")["google"]["collections"]["google.users"]["items"]
    assert "olivia.chen@redwood.example" in {user["email"] for user in users}


def test_a_burst_past_gmails_per_user_quota_is_refused_as_gmail_refuses_it(
    external_services: RunningExternalServices,
) -> None:
    message_id = _message_keys(external_services)["invoice-question"]
    # A full get costs 60 of a user's 6,000 units a minute: 100 fit, and the 101st does not.
    with httpx2.Client(headers={"Authorization": "Bearer {}".format(_GOOGLE_TOKEN)}) as client:
        burst = [
            client.get("{}/gmail/v1/users/me/messages/{}".format(external_services.google_url, message_id))
            for _ in range(101)
        ]
    # The quota is each user's own, and a cheaper call does not fit either once it is spent.
    cheap = _gmail_get(external_services, "me/profile")
    thomas = _gmail_get(external_services, "me/profile", token=_THOMAS_GOOGLE_TOKEN)

    assert [answer.status_code for answer in burst[:100]] == [200] * 100
    refused = burst[100]
    assert refused.status_code == 403
    assert refused.json() == {
        "error": {
            "code": 403,
            "message": "User Rate Limit Exceeded",
            "errors": [
                {"message": "User Rate Limit Exceeded", "domain": "usageLimits", "reason": "userRateLimitExceeded"}
            ],
            "status": "PERMISSION_DENIED",
        }
    }
    assert 1 <= int(refused.headers["retry-after"]) <= 60
    # Gmail documents no rate limit headers, so an admitted answer carries none.
    assert not {name for name in burst[0].headers if name.startswith(("x-ratelimit", "retry-after"))}
    assert (cheap.status_code, thomas.status_code) == (403, 200)
    assert _control(external_services, "health")["rate_limited"] == {"google:gmail_per_user": 2}


_THOMAS = "thomas.baird@redwood.example"


def _calendar(services: RunningExternalServices, path: str, token: str = _GOOGLE_TOKEN, **params: str) -> Any:
    answer = _calendar_get(services, path, token=token, **params)
    assert answer.status_code == 200, answer.text
    return answer.json()


def _event_ids(services: RunningExternalServices) -> dict[str, str]:
    """Each seeded event's id by its key, as the state dump holds them."""
    items = _control(services, "state")["google"]["collections"]["google.calendar_events"]["items"]
    return {item["seed_key"]: item["google_id"] for item in items if item["seed_key"]}


def _listed_summaries(services: RunningExternalServices, token: str = _GOOGLE_TOKEN, **params: str) -> list[str]:
    return [
        event["summary"] for event in _calendar(services, "calendars/primary/events", token=token, **params)["items"]
    ]


def _shifted_date_time(stamp: str) -> str:
    """A seed's instant as Calendar serves an event's dateTime under the test's shift: in the offset
    it was written in, to the second."""
    moved = datetime.fromisoformat(stamp) + timedelta(seconds=EXTERNAL_SERVICES_TEST_SHIFT_SECONDS)
    return moved.isoformat(timespec="seconds").replace("+00:00", "Z")


def _calendar_error(code: int, message: str, reason: str, **extra: str) -> dict[str, Any]:
    return {
        "error": {
            "errors": [{"domain": "global", "reason": reason, "message": message, **extra}],
            "code": code,
            "message": message,
        }
    }


def test_a_calendar_list_and_a_calendar_name_the_account_its_token_belongs_to(
    external_services: RunningExternalServices,
) -> None:
    listed = _calendar(external_services, "users/me/calendarList")
    by_primary = _calendar(external_services, "users/me/calendarList/primary")
    by_address = _calendar(external_services, "users/me/calendarList/{}".format(_MORGAN))
    calendar = _calendar(external_services, "calendars/primary")
    thomas = _calendar(external_services, "calendars/primary", token=_THOMAS_GOOGLE_TOKEN)
    probe = next(
        credential.probe for credential in service_named("google").credentials if credential.name == "google-calendar"
    )

    assert (listed["kind"], [entry["id"] for entry in listed["items"]]) == ("calendar#calendarList", [_MORGAN])
    (entry,) = listed["items"]
    assert entry == by_primary == by_address
    assert {key: entry[key] for key in ("kind", "summary", "timeZone", "accessRole", "primary", "selected")} == {
        "kind": "calendar#calendarListEntry",
        "summary": _MORGAN,
        # Most of Morgan's events are written at -07:00, so Morgan's calendar keeps that zone.
        "timeZone": "Etc/GMT+7",
        "accessRole": "owner",
        "primary": True,
        "selected": True,
    }
    assert entry["defaultReminders"] == [{"method": "popup", "minutes": 10}]
    assert {key: calendar[key] for key in ("kind", "id", "summary", "timeZone")} == {
        "kind": "calendar#calendar",
        "id": _MORGAN,
        "summary": _MORGAN,
        "timeZone": "Etc/GMT+7",
    }
    # Thomas's one event is written in UTC.
    assert (thomas["id"], thomas["timeZone"]) == (_THOMAS, "UTC")
    # The probe that shows a workspace reaches the fake reads the token's account off this answer.
    assert probe_identities(probe, json.dumps(calendar)) == (_MORGAN,)


def test_calendar_on_a_google_host_other_than_www_is_a_counted_path_no_api_takes(
    external_services: RunningExternalServices,
) -> None:
    on_gmail_host = httpx2.get(
        "{}/calendar/v3/calendars/primary".format(external_services.google_url),
        headers={"Authorization": "Bearer {}".format(_GOOGLE_TOKEN), "X-Forwarded-Host": "gmail.googleapis.com"},
    )

    assert on_gmail_host.status_code == 404
    assert on_gmail_host.headers["content-type"] == "text/html; charset=UTF-8"
    assert "<code>/calendar/v3/calendars/primary</code> was not found on this server." in on_gmail_host.text
    assert _control(external_services, "health")["unsupported_calls"] == {"google:path:/calendar/v3": 1}


def test_calendar_settings_are_calendars_defaults_in_the_primary_calendars_zone(
    external_services: RunningExternalServices,
) -> None:
    listed = _calendar(external_services, "users/me/settings")
    timezone = _calendar(external_services, "users/me/settings/timezone")
    week_start = _calendar(external_services, "users/me/settings/weekStart")
    thomas = _calendar(external_services, "users/me/settings/timezone", token=_THOMAS_GOOGLE_TOKEN)
    unknown = _calendar_get(external_services, "users/me/settings/noSuchSetting")

    assert listed["kind"] == "calendar#settings" and "nextSyncToken" not in listed
    assert {item["id"]: item["value"] for item in listed["items"]} == {
        "dateFieldOrder": "MDY",
        "format24HourTime": "false",
        "hideWeekends": "false",
        "locale": "en",
        "showDeclinedEvents": "true",
        "timezone": "Etc/GMT+7",
        "weekStart": "0",
    }
    assert {item["kind"] for item in listed["items"]} == {"calendar#setting"}
    assert timezone == next(item for item in listed["items"] if item["id"] == "timezone")
    assert set(timezone) == {"kind", "etag", "id", "value"}
    assert (week_start["id"], week_start["value"]) == ("weekStart", "0")
    assert thomas["value"] == "UTC"
    assert (unknown.status_code, unknown.json()) == (404, _calendar_error(404, "Not Found", "notFound"))
    assert _control(external_services, "health")["unsupported_calls"] == {}


def test_a_seeded_calendar_event_is_served_as_calendar_serves_one(external_services: RunningExternalServices) -> None:
    ids = _event_ids(external_services)
    event = _calendar(external_services, "calendars/primary/events/{}".format(ids["vendor-sync"]))
    offsite = _calendar(external_services, "calendars/{}/events/{}".format(_MORGAN, ids["offsite"]))
    listed = {item["id"]: item for item in _calendar(external_services, "calendars/primary/events")["items"]}

    created = _shifted_iso("2026-03-17T17:00:00.000Z")
    assert event == {
        "kind": "calendar#event",
        "etag": event["etag"],
        "id": ids["vendor-sync"],
        "status": "confirmed",
        "htmlLink": event["htmlLink"],
        "created": created,
        "updated": created,
        "summary": "Northwind invoice sync",
        "description": "Walk through invoice 4411 with Priya.",
        "location": "Room 4B",
        "creator": {"email": _MORGAN, "self": True},
        "organizer": {"email": _MORGAN, "self": True},
        "start": {"dateTime": _shifted_date_time("2026-03-17T10:00:00-07:00"), "timeZone": "Etc/GMT+7"},
        "end": {"dateTime": _shifted_date_time("2026-03-17T10:30:00-07:00"), "timeZone": "Etc/GMT+7"},
        "iCalUID": "{}@google.com".format(ids["vendor-sync"]),
        "sequence": 0,
        # The organizer is a guest of an event that has guests.
        "attendees": [
            {"email": _MORGAN, "organizer": True, "self": True, "responseStatus": "accepted"},
            {"email": "priya@northwind.example", "displayName": "Priya Shah", "responseStatus": "accepted"},
            {"email": _THOMAS, "displayName": "Thomas Baird", "responseStatus": "tentative"},
        ],
        "reminders": {"useDefault": True},
        "eventType": "default",
    }
    assert listed[ids["vendor-sync"]] == event
    # Ids are lowercase base32hex, as Calendar's are, and the link names the event on its calendar.
    assert all(
        len(event_id) == 26 and set(event_id) <= set("0123456789abcdefghijklmnopqrstuv") for event_id in ids.values()
    )
    eid = event["htmlLink"].removeprefix("https://www.google.com/calendar/event?eid=")
    assert base64.b64decode(eid + "=" * (-len(eid) % 4)).decode() == "{} {}".format(ids["vendor-sync"], _MORGAN)
    assert event["etag"] == '"{}"'.format(_shifted_ms("2026-03-17T17:00:00+00:00") * 2000)
    # An all-day event is its days, the end exclusive; it is after the seed's anchor, so it was
    # created by the time the data ends.
    assert (offsite["start"], offsite["end"]) == (
        {"date": _shifted_date("2026-03-26")},
        {"date": _shifted_date("2026-03-28")},
    )
    assert offsite["created"] == _shifted_iso("2026-03-21T00:00:00.000Z")
    assert "attendees" not in offsite and "location" not in offsite


def test_every_calendar_date_is_the_seeds_or_derived_from_it(external_services: RunningExternalServices) -> None:
    morgan = _calendar(external_services, "calendars/primary/events")
    thomas = _calendar(external_services, "calendars/primary/events", token=_THOMAS_GOOGLE_TOKEN)
    calendars = _calendar(external_services, "users/me/calendarList")

    # An event was created at the earlier of its start and the anchor.
    assert {event["summary"]: event["created"] for event in morgan["items"] + thomas["items"]} == {
        "Northwind invoice sync": _shifted_iso("2026-03-17T17:00:00.000Z"),
        "Q1 finance review": _shifted_iso("2026-03-21T00:00:00.000Z"),
        "Team offsite": _shifted_iso("2026-03-21T00:00:00.000Z"),
        "Planning block": _shifted_iso("2026-03-18T09:00:00.000Z"),
    }
    # A calendar was last changed with its latest event; its account, and so the calendar itself,
    # dates from the account's earliest record, Morgan's an email.
    assert (morgan["updated"], thomas["updated"]) == (
        _shifted_iso("2026-03-21T00:00:00.000Z"),
        _shifted_iso("2026-03-18T09:00:00.000Z"),
    )
    assert calendars["items"][0]["etag"] == '"{}"'.format(_shifted_ms("2026-03-12T06:00:00+00:00") * 2000)
    _assert_no_date_is_near_the_wall_clock(morgan, thomas)


def test_calendar_lists_events_by_time_bounds_order_and_pages(external_services: RunningExternalServices) -> None:
    shifted = _shifted_iso
    everything = _calendar(external_services, "calendars/primary/events")
    # timeMin bounds an event's end and timeMax its start, both exclusively.
    after_sync = _listed_summaries(external_services, timeMin=shifted("2026-03-17T17:30:00.000Z"))
    before_review = _listed_summaries(external_services, timeMax=shifted("2026-03-24T21:00:00.000Z"))
    within = _listed_summaries(
        external_services, timeMin=shifted("2026-03-20T00:00:00.000Z"), timeMax=shifted("2026-03-27T00:00:00.000Z")
    )
    by_start = _listed_summaries(external_services, orderBy="startTime", singleEvents="true")
    by_update = _listed_summaries(external_services, orderBy="updated")
    unordered = _calendar_get(external_services, "calendars/primary/events", orderBy="startTime")
    empty_range = _calendar_get(
        external_services,
        "calendars/primary/events",
        timeMin=shifted("2026-03-20T00:00:00.000Z"),
        timeMax=shifted("2026-03-20T00:00:00.000Z"),
    )
    no_offset = _calendar_get(external_services, "calendars/primary/events", timeMin="2036-03-20T00:00:00")

    assert set(everything) == {
        "kind",
        "etag",
        "summary",
        "updated",
        "timeZone",
        "accessRole",
        "defaultReminders",
        "items",
    }
    assert (everything["kind"], everything["summary"], everything["timeZone"], everything["accessRole"]) == (
        "calendar#events",
        _MORGAN,
        "Etc/GMT+7",
        "owner",
    )
    assert after_sync == ["Q1 finance review", "Team offsite"]
    assert before_review == ["Northwind invoice sync"]
    assert within == ["Q1 finance review", "Team offsite"]
    assert by_start == ["Northwind invoice sync", "Q1 finance review", "Team offsite"]
    # The two events created at the anchor tie on their update, and fall back to their start.
    assert by_update == ["Northwind invoice sync", "Q1 finance review", "Team offsite"]
    assert (unordered.status_code, unordered.json()) == (
        400,
        _calendar_error(400, "The requested ordering is not available for the particular query.", "badRequest"),
    )
    assert (empty_range.status_code, empty_range.json()["error"]["errors"][0]) == (
        400,
        {
            "domain": "calendar",
            "reason": "timeRangeEmpty",
            "message": "The specified time range is empty.",
            "locationType": "parameter",
            "location": "timeMax",
        },
    )
    assert (no_offset.status_code, no_offset.json()) == (400, _calendar_error(400, "Bad Request", "badRequest"))
    # Calendar returns an empty list rather than leaving it out.
    assert (
        _calendar(external_services, "calendars/primary/events", timeMax=shifted("2026-01-01T00:00:00.000Z"))["items"]
        == []
    )


def test_calendar_pages_250_events_at_a_time_unless_asked_otherwise(
    external_services: RunningExternalServices,
) -> None:
    many = [
        {
            "key": "standup-{}".format(day),
            "owner": _MORGAN,
            "summary": "Standup {}".format(day),
            "start": "2026-02-{:02d}T09:00:00-07:00".format(day),
            "end": "2026-02-{:02d}T09:15:00-07:00".format(day),
        }
        for day in range(1, 13)
    ]
    assert _add(external_services, "google", json.dumps({"events": many})).status_code == 200

    whole = _calendar(external_services, "calendars/primary/events")
    first = _calendar(external_services, "calendars/primary/events", maxResults="5")
    second = _calendar(external_services, "calendars/primary/events", maxResults="5", pageToken=first["nextPageToken"])
    last = _calendar(external_services, "calendars/primary/events", maxResults="5", pageToken=second["nextPageToken"])
    pages = [[event["summary"] for event in page["items"]] for page in (first, second, last)]
    malformed = _calendar_get(
        external_services, "calendars/primary/events", pageToken="CiAKGjBpNDd2Nmp2Zml2cXRwYjBpOXA"
    )
    none_asked = _calendar_get(external_services, "calendars/primary/events", maxResults="0")

    # The package pages ten at a time; Calendar 250.
    assert len(whole["items"]) == 15 and "nextPageToken" not in whole
    assert [len(page) for page in pages] == [5, 5, 5]
    assert "nextPageToken" not in last
    assert [summary for page in pages for summary in page] == [event["summary"] for event in whole["items"]]
    assert (malformed.status_code, malformed.json()["error"]["errors"][0]["location"]) == (400, "pageToken")
    assert (none_asked.status_code, none_asked.json()["error"]["errors"][0]["location"]) == (400, "maxResults")


def test_an_inserted_calendar_event_is_listed_and_a_deleted_one_is_cancelled(
    external_services: RunningExternalServices,
) -> None:
    headers = {"Authorization": "Bearer {}".format(_GOOGLE_TOKEN), "X-Forwarded-Host": "www.googleapis.com"}
    events_url = "{}/calendar/v3/calendars/primary/events".format(external_services.google_url)
    # A day between the finance review and the offsite, as the trial sees them; Los Angeles keeps
    # daylight time then, as the calendar's own -07:00 does.
    day = _shifted_date("2026-03-25")
    inserted = httpx2.post(
        events_url,
        headers=headers,
        json={
            "summary": "Invoice follow-up",
            "start": {"dateTime": "{}T09:00:00".format(day), "timeZone": "America/Los_Angeles"},
            "end": {"dateTime": "{}T16:30:00Z".format(day)},
            "attendees": [{"email": "priya@northwind.example", "optional": True, "responseStatus": "maybe"}],
            "recurrence": ["RRULE:FREQ=WEEKLY"],
        },
    )
    assert inserted.status_code == 200, inserted.text
    event = inserted.json()
    got = _calendar(external_services, "calendars/primary/events/{}".format(event["id"]))
    listed = _listed_summaries(external_services, orderBy="startTime", singleEvents="true")
    sync_id = _event_ids(external_services)["vendor-sync"]
    deleted = httpx2.delete("{}/{}".format(events_url, sync_id), headers=headers)
    after_delete = _listed_summaries(external_services)
    with_deleted = _calendar(external_services, "calendars/primary/events", showDeleted="true")["items"]
    cancelled = _calendar(external_services, "calendars/primary/events/{}".format(sync_id))
    deleted_again = httpx2.delete("{}/{}".format(events_url, sync_id), headers=headers)
    no_end = httpx2.post(events_url, headers=headers, json={"summary": "x", "start": {"date": day}})
    one_day = {"start": {"date": day}, "end": {"date": _shifted_date("2026-03-26")}}
    tentative = httpx2.post(events_url, headers=headers, json={"summary": "Maybe", "status": "tentative", **one_day})
    born_cancelled = httpx2.post(
        events_url, headers=headers, json={"summary": "Gone", "status": "cancelled", **one_day}
    )

    assert got == event
    assert (event["start"], event["end"]) == (
        {"dateTime": "{}T09:00:00-07:00".format(day), "timeZone": "America/Los_Angeles"},
        {"dateTime": "{}T09:30:00-07:00".format(day), "timeZone": "Etc/GMT+7"},
    )
    assert [(a["email"], a["responseStatus"]) for a in event["attendees"]] == [
        (_MORGAN, "accepted"),
        ("priya@northwind.example", "needsAction"),
    ]
    assert listed == ["Northwind invoice sync", "Q1 finance review", "Invoice follow-up", "Team offsite"]
    assert (deleted.status_code, deleted.text) == (204, "")
    assert "Northwind invoice sync" not in after_delete
    assert {e["summary"]: e["status"] for e in with_deleted}["Northwind invoice sync"] == "cancelled"
    assert cancelled["status"] == "cancelled"
    assert (deleted_again.status_code, deleted_again.json()) == (
        410,
        _calendar_error(410, "Resource has been deleted", "deleted"),
    )
    assert (no_end.status_code, no_end.json()) == (400, _calendar_error(400, "Missing end time.", "required"))
    assert (tentative.json()["status"], born_cancelled.json()["status"]) == ("tentative", "confirmed")
    # The insert's recurrence, a guest's optional flag and unknown response, and a status a new event
    # cannot have are not kept, and each is counted.
    assert _control(external_services, "health")["unsupported_calls"] == {
        "google:calendar:body:recurrence": 1,
        "google:calendar:body:attendees.optional": 1,
        "google:calendar:body:attendees.responseStatus": 1,
        "google:calendar:body:status": 1,
    }


def test_another_accounts_calendar_is_not_found(external_services: RunningExternalServices) -> None:
    """Calendar answers a calendar the caller has no access to as one that does not exist, with a 404
    rather than a 403, so the fake does the same for another seeded account's calendar and for an
    event on it."""
    thomas_event = _event_ids(external_services)["thomas-planning"]
    answers = [
        _calendar_get(external_services, "calendars/{}/events".format(_THOMAS)),
        _calendar_get(external_services, "calendars/{}".format(_THOMAS)),
        _calendar_get(external_services, "users/me/calendarList/{}".format(_THOMAS)),
        _calendar_get(external_services, "calendars/primary/events/{}".format(thomas_event)),
        _calendar_get(external_services, "calendars/{}/events/{}".format(_THOMAS, thomas_event)),
    ]
    anonymous = _calendar_get(external_services, "calendars/primary", token=None)

    for answer in answers:
        assert (answer.status_code, answer.json()) == (404, _calendar_error(404, "Not Found", "notFound"))
    assert (anonymous.status_code, anonymous.json()["error"]["errors"][0]["reason"]) == (401, "required")
    assert _control(external_services, "health")["unsupported_calls"] == {}


def test_a_calendar_method_or_parameter_the_fake_lacks_is_googles_not_found_or_served_and_counted(
    external_services: RunningExternalServices,
) -> None:
    headers = {"Authorization": "Bearer {}".format(_GOOGLE_TOKEN), "X-Forwarded-Host": "www.googleapis.com"}
    base = "{}/calendar/v3".format(external_services.google_url)
    sync_id = _event_ids(external_services)["vendor-sync"]
    lacking = [
        httpx2.patch("{}/calendars/primary/events/{}".format(base, sync_id), headers=headers, json={"summary": "x"}),
        httpx2.post("{}/calendars/primary/events/quickAdd".format(base), headers=headers, params={"text": "x"}),
        httpx2.get("{}/calendars/primary/events/{}/instances".format(base, sync_id), headers=headers),
        httpx2.post("{}/freeBusy".format(base), headers=headers, json={}),
        httpx2.get("{}/colors".format(base), headers=headers),
        httpx2.get("{}/calendars/primary/acl".format(base), headers=headers),
    ]
    with_parameters = [
        _calendar_get(external_services, "calendars/primary/events", syncToken="CPDAlvWDx70CEPDAlvWDx70CGAU="),
        _calendar_get(external_services, "calendars/primary/events", iCalUID="x@google.com"),
        _calendar_get(external_services, "calendars/primary/events", q="invoice", prettyPrint="false"),
        _calendar_get(external_services, "calendars/primary/events", fields="items(summary)"),
    ]

    for answer in lacking:
        assert answer.status_code == 404
        assert answer.headers["content-type"] == "text/html; charset=UTF-8"
        assert "<code>{}</code> was not found on this server.".format(answer.request.url.path) in answer.text
    assert [answer.status_code for answer in with_parameters] == [200] * 4
    # A search is answered by the words in an event's text, and not counted.
    assert [event["summary"] for event in with_parameters[2].json()["items"]] == ["Northwind invoice sync"]
    assert _control(external_services, "health")["unsupported_calls"] == {
        "google:calendar:PATCH calendars/{calendarId}/events/{eventId}": 1,
        "google:calendar:POST calendars/{calendarId}/events/quickAdd": 1,
        "google:calendar:GET calendars/{calendarId}/events/{eventId}/instances": 1,
        "google:calendar:POST freeBusy": 1,
        "google:calendar:GET colors": 1,
        "google:calendar:GET calendars/{calendarId}/acl": 1,
        "google:calendar:syncToken": 1,
        "google:calendar:iCalUID": 1,
        "google:calendar:fields": 1,
    }


def test_a_calendar_update_adds_its_events_with_the_seeds_shift(external_services: RunningExternalServices) -> None:
    added = _add(
        external_services, "google", external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, "google")
    )
    calendars = _control(external_services, "state")["google"]["collections"]["google.calendars"]["items"]
    call = next(
        event
        for event in _calendar(external_services, "calendars/primary/events")["items"]
        if event["summary"] == "Corrected invoice call"
    )

    assert added.status_code == 200, added.text
    assert added.json()["added"]["calendar_events"] == 1
    assert call["start"] == {"dateTime": _shifted_date_time("2026-03-23T09:00:00-07:00"), "timeZone": "Etc/GMT+7"}
    assert call["id"] == _event_ids(external_services)["corrected-invoice-call"]
    assert [a["email"] for a in call["attendees"]] == [_MORGAN, "olivia.chen@redwood.example"]
    # The update's new account has its primary calendar too, in UTC with no event of its own.
    assert {calendar["google_id"]: calendar["time_zone"] for calendar in calendars}[
        "olivia.chen@redwood.example"
    ] == "UTC"


def test_a_burst_past_calendars_per_user_quota_is_refused_as_calendar_refuses_it(
    external_services: RunningExternalServices,
) -> None:
    # Every request costs one of a user's 600 a minute: 600 fit, and the 601st does not.
    with httpx2.Client(
        headers={"Authorization": "Bearer {}".format(_GOOGLE_TOKEN), "X-Forwarded-Host": "www.googleapis.com"}
    ) as client:
        burst = [
            client.get("{}/calendar/v3/calendars/primary".format(external_services.google_url)) for _ in range(601)
        ]
    # The quota is each user's own and Calendar's own: Thomas, and Morgan's Gmail, are still served.
    thomas = _calendar_get(external_services, "calendars/primary", token=_THOMAS_GOOGLE_TOKEN)
    gmail = _gmail_get(external_services, "me/profile")

    assert [answer.status_code for answer in burst[:600]] == [200] * 600
    refused = burst[600]
    assert (refused.status_code, refused.json()) == (
        403,
        {
            "error": {
                "errors": [
                    {"domain": "usageLimits", "reason": "userRateLimitExceeded", "message": "User Rate Limit Exceeded"}
                ],
                "code": 403,
                "message": "User Rate Limit Exceeded",
            }
        },
    )
    assert 1 <= int(refused.headers["retry-after"]) <= 60
    assert not {name for name in burst[0].headers if name.startswith(("x-ratelimit", "retry-after"))}
    assert (thomas.status_code, gmail.status_code) == (200, 200)
    assert _control(external_services, "health")["rate_limited"] == {"google:calendar_per_user": 1}
