#!/usr/bin/env python3
"""Rewrites tests/test_launcher.py from the dialect of mngr-internal's
test_external_services_launcher.py into this repository's, after a merge
from the filtered mngr-internal history brings new tests across.

The monorepo's tests take their fixtures from imbue.minds_evals.conftest and
read fixture files through imbue.minds_evals.testing; here the same tests take
them from tests/conftest.py. Idempotent: a file already in this dialect is
left as it is. Three of the monorepo's tests hold its seed checks to the
launcher and have no place here; they are cut by name. Other tests post an
update through those checks as well as to the launcher; here they post it to
the launcher alone (SEED_CHECKS)."""

import re
import sys
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "tests" / "test_launcher.py"

HEADER = '''"""The real launcher on the fixture seeds, driven over HTTP."""

import base64
import email
import json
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

import httpx
import pytest

from conftest import TEST_FAULTS
from conftest import TEST_GOOGLE_FAULTS
from conftest import TEST_LINEAR_REQUEST_LIMIT
from conftest import TEST_RATE_LIMIT_WINDOW_SECONDS
from conftest import TEST_SCHEDULES
from conftest import TEST_SHIFT_SECONDS
from conftest import RunningFakes
from conftest import fixture_document
from conftest import fixture_text

'''

# The monorepo's tests of its own seed checks, which stay there.
CUT_FROM = "def test_the_launcher_takes_every_fixture_the_checks_accept("
CUT_TO = "def test_the_access_log_holds_one_line_per_request_and_no_token("
# Records those tests place, which tests outside the cut post too: kept.
KEEP_FROM = "_PLACEABLE_ISSUE = {"
KEEP_TO = "\n\n\n@pytest.mark.parametrize("

REPLACEMENTS = [
    ("httpx2", "httpx"),
    ("RunningExternalServices", "RunningFakes"),
    ("external_services_with_short_rate_limit_windows", "fakes_with_short_rate_limit_windows"),
    ("external_services_with_a_small_linear_request_bucket", "fakes_with_a_small_linear_request_bucket"),
    ("external_services_started_mid_day", "fakes_started_mid_day"),
    ("slack_only_external_services", "slack_only_fakes"),
    ("unnamed_google_external_services", "unnamed_google_fakes"),
    ("unlimited_external_services", "unlimited_fakes"),
    ("faulted_external_services", "faulted_fakes"),
    ("external_services_fixture_text(EXTERNAL_SERVICES_UPDATE_FIXTURE, ", 'fixture_text("update", '),
    ("external_services_fixture_text(EXTERNAL_SERVICES_REFUSED_UPDATE_FIXTURE, ", 'fixture_text("refused_update", '),
    ("external_services_fixture_text(EXTERNAL_SERVICES_SEED_FIXTURE, ", 'fixture_text("seed", '),
    ("external_services_document(EXTERNAL_SERVICES_SEED_FIXTURE, ", 'fixture_document("seed", '),
    ("external_services_document(EXTERNAL_SERVICES_UPDATE_FIXTURE, ", 'fixture_document("update", '),
    ("EXTERNAL_SERVICES_TEST_RATE_LIMIT_WINDOW_SECONDS", "TEST_RATE_LIMIT_WINDOW_SECONDS"),
    ("EXTERNAL_SERVICES_TEST_LINEAR_REQUEST_LIMIT", "TEST_LINEAR_REQUEST_LIMIT"),
    ("EXTERNAL_SERVICES_TEST_SHIFT_SECONDS", "TEST_SHIFT_SECONDS"),
    ("EXTERNAL_SERVICES_TEST_FAULTS", "TEST_FAULTS"),
    ("EXTERNAL_SERVICES_TEST_GOOGLE_FAULTS", "TEST_GOOGLE_FAULTS"),
    ("EXTERNAL_SERVICES_TEST_SCHEDULES", "TEST_SCHEDULES"),
    ("external_services", "fakes"),
]

# The monorepo's wait_for, as a plain loop.
WAITS = [
    (
        '''    wait_for(
        lambda: httpx.get("{}/api/users.list".format(services.slack_url), headers=_SLACK_HEADERS).status_code == 200,
        timeout=TEST_RATE_LIMIT_WINDOW_SECONDS + 3,
        poll_interval=0.1,
        error_message="users.list was still refused after its window",
    )
''',
        '''    deadline = time.monotonic() + TEST_RATE_LIMIT_WINDOW_SECONDS + 3
    while httpx.get("{}/api/users.list".format(services.slack_url), headers=_SLACK_HEADERS).status_code != 200:
        assert time.monotonic() < deadline, "users.list was still refused after its window"
        time.sleep(0.1)
''',
    ),
    (
        '''    wait_for(served, timeout=seconds + 3, poll_interval=0.25, error_message="the episode never ended")
''',
        '''    deadline = time.monotonic() + seconds + 3
    while not served():
        assert time.monotonic() < deadline, "the episode never ended"
        time.sleep(0.25)
''',
    ),
]

# Where a test posts an update through the monorepo's seed checks as well as to the launcher: here it
# posts to the launcher alone. Written in the monorepo's dialect, and applied before REPLACEMENTS.
SEED_CHECKS = [
    (
        """    service = service_named("google")
    known = parse_service_seed(
        service, external_services_fixture_text(EXTERNAL_SERVICES_SEED_FIXTURE, "google"), "seed"
    ).known
    refusal = """,
        """    refusal = """,
    ),
    (
        """        if is_real:
            parse_service_update(service, json.dumps(update), known, "update", "mirror")
            assert added.status_code == 200, (offset, added.text)
        else:
            with pytest.raises(TaskAuthoringError, match=re.escape(refusal)):
                parse_service_update(service, json.dumps(update), known, "update", "mirror")
            assert added.status_code""",
        """        if is_real:
            assert added.status_code == 200, (offset, added.text)
        else:
            assert added.status_code""",
    ),
    (
        """def _checked(
    services: RunningExternalServices, known: KnownRecords, after: str, update: dict[str, Any]
) -> KnownRecords:
    \"\"\"Post a Slack update the checks accept, naming the step it follows, and return what the checks
    say the fake holds afterwards: the checks promise that a file they accept is one the launcher takes.\"\"\"
    held = parse_service_update(service_named("slack"), json.dumps(update), known, "update", after)
    added = _add_after(services, "slack", after, update)
    assert added.status_code == 200, added.text
    return held


def _refused(services: RunningExternalServices, known: KnownRecords, after: str, update: dict[str, Any]) -> str:
    \"\"\"Post a Slack update the checks refuse, and return the launcher's refusal, which agrees.\"\"\"
    with pytest.raises(TaskAuthoringError):
        parse_service_update(service_named("slack"), json.dumps(update), known, "update", after)
    refused = _add_after(services, "slack", after, update)
    assert refused.status_code == 400, refused.text
    return refused.json()["error"]


def _slack_seed_known() -> KnownRecords:
    return parse_service_seed(
        service_named("slack"), external_services_fixture_text(EXTERNAL_SERVICES_SEED_FIXTURE, "slack"), "seed"
    ).known
""",
        """def _checked(services: RunningExternalServices, known: None, after: str, update: dict[str, Any]) -> None:
    \"\"\"Post a Slack update the launcher takes, naming the step it follows. `known` stands where the
    monorepo threads what its seed checks hold, so the tests read as they do there.\"\"\"
    added = _add_after(services, "slack", after, update)
    assert added.status_code == 200, added.text
    return known


def _refused(services: RunningExternalServices, known: None, after: str, update: dict[str, Any]) -> str:
    \"\"\"Post a Slack update the launcher refuses, and return its refusal.\"\"\"
    refused = _add_after(services, "slack", after, update)
    assert refused.status_code == 400, refused.text
    return refused.json()["error"]


def _slack_seed_known() -> None:
    return None
""",
    ),
    (
        """    assert known.holds("channels", "oncall") and known.holds("channels", "eng-oncall")
""",
        "",
    ),
]


# What the monorepo's probe reads off an answer, which only its harness knows.
HARNESS_ONLY = [
    '''    probe = next(
        credential.probe for credential in service_named("google").credentials if credential.name == "google-calendar"
    )
''',
    '''    # The probe that shows a workspace reaches the fake reads the token's account off this answer.
    assert probe_identities(probe, json.dumps(calendar)) == (_MORGAN,)
''',
]


def port(text: str) -> str:
    if "_SLACK_TOKEN = " in text:
        text = HEADER + text[text.index("_SLACK_TOKEN = ") :]
    if CUT_FROM in text and CUT_TO in text:
        cut = text[text.index(CUT_FROM) : text.index(CUT_TO)]
        kept = ""
        if KEEP_FROM in cut:
            start = cut.index(KEEP_FROM)
            kept = cut[start : cut.index(KEEP_TO, start)] + "\n\n\n"
        text = text[: text.index(CUT_FROM)] + kept + text[text.index(CUT_TO) :]
    for old, new in SEED_CHECKS:
        text = text.replace(old, new)
    for old, new in REPLACEMENTS:
        text = text.replace(old, new)
    for old, new in WAITS:
        text = text.replace(old, new)
    for old in HARNESS_ONLY:
        text = text.replace(old, "")
    return text


def main() -> int:
    text = PATH.read_text()
    ported = port(text)
    leftovers = [
        name
        for name in (
            "from imbue",
            "EXTERNAL_SERVICES",
            "parse_service",
            "KnownRecords",
            "TaskAuthoringError",
            "service_named",
            "wait_for(",
            "probe_identities",
            "httpx2",
        )
        if name in ported
    ]
    if leftovers:
        print("not ported: {}".format(", ".join(leftovers)), file=sys.stderr)
        return 1
    if ported != text:
        PATH.write_text(ported)
        print("ported {}".format(PATH))
    return 0


if __name__ == "__main__":
    sys.exit(main())
