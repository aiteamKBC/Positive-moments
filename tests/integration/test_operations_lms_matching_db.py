"""
Operations LMS matching against the REAL schema (isolated test database only).

Proves the chain that broke on 2026-11-27 end to end: the Operations step saves the
existing matcher's decision through the existing repository on its own autocommit
connection, the decision is committed (visible to another connection), the LMS
attendance source reads it as VERIFIED, and the Publisher later recording the same
decision changes nothing. The LMS itself is a fake snapshot; nothing leaves the test DB.

Applies the proposed migrations 024-026 for real and always removes them again with
their own rollback scripts, as test_publisher_foundation_concurrency.py does.
"""
from __future__ import annotations

import psycopg
import pytest

from app.attendance.lms_match_refresh import COMPLETED, OperationsLmsMatching
from app.attendance.lms_source import LmsAttendanceSource, register_connection_factory
from app.config.settings import Settings
from app.db.repositories.lms_matches import LmsMatchRepository
from app.lms.matching import VERIFIED, MatchConfig, match_lecture
from app.lms.sources import load_lectures
from tests.integration.publisher_db import MARKER_UPN, MIGRATIONS, NEW_TABLES, ROLLBACKS, applied, lecture_row
from tests.unit.lms_fakes import START, occurrence, private_url, snapshot
from tools.integration_db_guard import assert_isolated

DAY = START.date()
URL_KEY = private_url("19:meeting_OPSLMSa1@thread.v2")
DELETE_ORDER = ("bunny_publisher_events", "bunny_publisher_jobs", "bunny_publisher_heartbeats",
                "bunny_lms_occurrence_coverage", "bunny_lms_occurrence_links", "bunny_lms_match_evaluations",
                "bunny_caption_current", "bunny_caption_publications", "bunny_videos")


def _teardown(connection):
    present = set(applied(connection))
    for table in DELETE_ORDER:
        if table in present:
            connection.execute(f"DELETE FROM public.{table}")
    connection.execute("DELETE FROM public.lecture_sessions WHERE calendar_user_upn = %s", (MARKER_UPN,))
    for path in ROLLBACKS:
        connection.execute(path.read_text(encoding="utf-8"))
    assert applied(connection) == []


@pytest.fixture(scope="module")
def url():
    url = Settings.from_environment().database_url
    if not url:
        pytest.skip("no approved test database (TEST_DATABASE_URL)")
    admin = psycopg.connect(url, autocommit=True)
    try:
        assert_isolated(admin)
        assert "test" in admin.execute("SELECT current_database()").fetchone()[0]
        _teardown(admin)
        for path in MIGRATIONS:
            admin.execute(path.read_text(encoding="utf-8"))
        assert applied(admin) == list(NEW_TABLES)
        yield url
    finally:
        try:
            _teardown(admin)
        finally:
            admin.close()


class FakeLms:
    def __init__(self, snap):
        self.snap = snap

    def load(self, start, end):
        return self.snap


def test_operations_saves_the_decision_that_lms_attendance_then_reads(url):
    with psycopg.connect(url) as connection:
        assert_isolated(connection)
        lecture_id = lecture_row(connection, START)
        connection.execute("UPDATE public.lecture_sessions SET join_url = %s WHERE lecture_id = %s",
                           (URL_KEY, lecture_id))
        connection.commit()
    occ = occurrence(url=URL_KEY, status="completed")
    matcher = OperationsLmsMatching(connection_factory=register_connection_factory(url),
                                    lms_source=FakeLms(snapshot(occ)), test_programmes="")

    outcome = matcher.refresh(DAY, DAY, lecture_ids=[lecture_id])

    assert outcome["status"] == COMPLETED and outcome["summary"] == {VERIFIED: 1}
    with psycopg.connect(url) as reader:                    # committed, seen from elsewhere
        assert_isolated(reader)
        match = LmsAttendanceSource()._persisted_match(reader, lecture_id)
        assert match is not None and match.status == VERIFIED
        assert [link.occurrence_id for link in match.links] == [occ.occurrence_id]
    # The Publisher recording the identical decision later is a no-op, not a new decision.
    with psycopg.connect(url, autocommit=True) as publisher:
        assert_isolated(publisher)
        facts = next(l for l in load_lectures(publisher, DAY, DAY) if l.lecture_id == lecture_id)
        again = LmsMatchRepository().record(publisher, match_lecture(facts, snapshot(occ), MatchConfig()),
                                            lecture_scheduled_start=facts.scheduled_start)
        assert again.status == VERIFIED and not again.changed
        assert publisher.execute("SELECT count(*) FROM public.bunny_lms_match_evaluations "
                                 "WHERE lecture_id = %s", (lecture_id,)).fetchone()[0] == 1
