"""
Operations-side saving of LMS match decisions (app/attendance/lms_match_refresh.py).

The step must be the Publisher planner's decision step, unchanged: same lectures, same
LMS window, same MatchConfig, same evaluate/persist. In-memory fakes only: no database,
no LMS, no Graph. Every identifier is synthetic.
"""
from datetime import date, datetime, timedelta, timezone

import pytest

from app.attendance import lms_match_refresh as refresh_module
from app.attendance.lms_match_refresh import (
    COMPLETED,
    FAILED,
    REFUSED_TEST_PROGRAMMES_UNSET,
    OperationsLmsMatching,
)
from app.config.settings import Settings
from app.lms import service as lms_service
from app.lms.sources import LectureFacts, LmsSnapshot, window_for
from app.publisher import planner as planner_module
from app.publisher.planner import PlanSummary, Planner
from tests.unit import lms_fakes as fakes

DAY = fakes.START.date()


class FakeConnection:
    def __init__(self):
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False


class FakeLms:
    def __init__(self, snapshot=None, error=None):
        self.snapshot, self.error, self.windows = snapshot, error, []

    def load(self, start, end):
        self.windows.append((start, end))
        if self.error:
            raise self.error
        return self.snapshot


def scenario():
    """Three lectures: one verified, one with no LMS session, one a test programme."""
    real = fakes.occurrence(url=fakes.private_url("19:meeting_REALa1@thread.v2"))
    test = fakes.occurrence(url=fakes.private_url("19:meeting_TESTa1@thread.v2"),
                            programme="Final Test", start=fakes.START + timedelta(hours=3))
    lectures = [
        fakes.lecture(url=fakes.private_url("19:meeting_REALa1@thread.v2")),
        fakes.lecture(url=fakes.private_url("19:meeting_NONEa1@thread.v2")),
        fakes.lecture(url=fakes.private_url("19:meeting_TESTa1@thread.v2"),
                      start=fakes.START + timedelta(hours=3)),
    ]
    start, end = window_for(DAY, DAY)
    return lectures, LmsSnapshot(occurrences=(real, test), shares={}, window_start=start, window_end=end)


@pytest.fixture
def captured(monkeypatch):
    """Capture persist() calls instead of writing; feed both callers the same lectures."""
    lectures, snapshot = scenario()
    calls = []

    def persist(connection, given, results, repository=None):
        calls.append({"lectures": list(given), "results": list(results)})
        return {"recorded": len(results)}

    monkeypatch.setattr(lms_service, "persist", persist)
    monkeypatch.setattr(refresh_module, "load_lectures", lambda c, a, b: list(lectures))
    monkeypatch.setattr(planner_module, "load_lectures", lambda c, a, b: list(lectures))
    return lectures, snapshot, calls


def operations(snapshot, programmes="Final Test", connection=None):
    connection = connection or FakeConnection()
    return OperationsLmsMatching(connection_factory=lambda: connection, lms_source=FakeLms(snapshot),
                                 test_programmes=programmes), connection


def test_decisions_are_identical_to_the_publisher_planners(captured, monkeypatch):
    lectures, snapshot, calls = captured
    monkeypatch.setattr(lms_service, "reconcile_coverage", lambda *a, **k: [])
    monkeypatch.setattr(planner_module.LmsMatchRepository, "upsert_coverage", lambda *a, **k: None)

    class Config:
        test_programmes = "Final Test"

    planner_lms = FakeLms(snapshot)
    planner = Planner(config=Config(), connect=None, lms_source=planner_lms)
    planner._match(object(), DAY, DAY, datetime.now(timezone.utc), PlanSummary())

    matcher, _ = operations(snapshot)
    outcome = matcher.refresh(DAY, DAY)

    assert outcome["status"] == COMPLETED and outcome["lectures"] == 3
    publisher, ours = calls
    assert ours["lectures"] == publisher["lectures"]
    assert ours["results"] == publisher["results"]                 # same decisions, field for field
    assert matcher.lms_source.windows == planner_lms.windows       # same LMS window
    statuses = sorted(r.status for r in ours["results"])
    assert "VERIFIED" in statuses and len(set(statuses)) > 1        # the scenario is not trivial


def test_the_test_programme_list_changes_decisions_so_an_unset_list_refuses(captured):
    _, snapshot, calls = captured
    opened = []
    matcher = OperationsLmsMatching(connection_factory=lambda: opened.append(1),
                                    lms_source=FakeLms(snapshot), test_programmes=None)
    assert matcher.refresh(DAY, DAY) == {"status": REFUSED_TEST_PROGRAMMES_UNSET}
    assert calls == [] and opened == [] and matcher.lms_source.windows == []


def test_an_empty_programme_list_is_an_explicit_setting_and_runs(captured):
    _, snapshot, calls = captured
    matcher, _ = operations(snapshot, programmes="")
    assert matcher.refresh(DAY, DAY)["status"] == COMPLETED and len(calls) == 1


def test_an_lms_failure_is_reported_writes_nothing_and_closes_the_connection(captured):
    _, _, calls = captured
    connection = FakeConnection()
    matcher = OperationsLmsMatching(connection_factory=lambda: connection,
                                    lms_source=FakeLms(error=RuntimeError("down")), test_programmes="")
    assert matcher.refresh(DAY, DAY) == {"status": FAILED, "error": "RuntimeError"}
    assert calls == [] and connection.closed


def test_a_lecture_scoped_run_evaluates_only_that_lecture(captured):
    lectures, snapshot, calls = captured
    matcher, _ = operations(snapshot)
    outcome = matcher.refresh(DAY, DAY, lecture_ids=[lectures[0].lecture_id])
    assert outcome["lectures"] == 1
    assert [l.lecture_id for l in calls[0]["lectures"]] == [lectures[0].lecture_id]


def test_a_scope_with_no_lecture_in_the_window_reads_nothing(captured):
    _, snapshot, calls = captured
    matcher, _ = operations(snapshot)
    assert matcher.refresh(DAY, DAY, lecture_ids=["not-in-window"])["lectures"] == 0
    assert calls == [] and matcher.lms_source.windows == []


# -- configuration -----------------------------------------------------------------------

def settings(**overrides):
    base = dict(database_url="postgresql://pipeline.invalid/db", aptem_database_url="", graph_tenant_id="",
                graph_client_id="", graph_client_secret="", graph_scope="", graph_base_url="",
                calendar_user_upn="")
    return Settings(**{**base, **overrides})


def test_on_only_with_lms_database_url_and_the_publishers_test_programmes():
    assert OperationsLmsMatching.from_settings(settings()) is None
    assert OperationsLmsMatching.from_settings(None) is None
    built = OperationsLmsMatching.from_settings(settings(
        lms_database_url="postgresql://lms.invalid/x", lms_test_programmes="Final Test"))
    assert built is not None and built.test_programmes == "Final Test"
    assert built.lms_source._database_url == "postgresql://lms.invalid/x"      # the one LMS connection
    unset = OperationsLmsMatching.from_settings(settings(lms_database_url="postgresql://lms.invalid/x"))
    assert unset.refresh(DAY, DAY) == {"status": REFUSED_TEST_PROGRAMMES_UNSET}


def test_settings_read_the_publishers_names_and_keep_an_absent_list_distinct_from_empty(monkeypatch):
    monkeypatch.setattr("app.config.settings.load_canonical_env", lambda *a, **k: None)
    monkeypatch.setenv("LMS_DATABASE_URL", " postgresql://lms.invalid/x ")
    monkeypatch.delenv("PUBLISHER_LMS_TEST_PROGRAMMES", raising=False)
    loaded = Settings.from_environment()
    assert loaded.lms_database_url == "postgresql://lms.invalid/x"
    assert loaded.lms_test_programmes is None
    monkeypatch.setenv("PUBLISHER_LMS_TEST_PROGRAMMES", "Final Test")
    assert Settings.from_environment().lms_test_programmes == "Final Test"
    monkeypatch.setenv("PUBLISHER_LMS_TEST_PROGRAMMES", "")
    assert Settings.from_environment().lms_test_programmes == ""


def test_a_dry_run_orchestrator_never_gets_the_matcher_and_unset_config_changes_nothing(monkeypatch):
    from app.orchestration import factory
    monkeypatch.setattr(factory.N8nReadOnlyGateway, "from_environment", classmethod(lambda cls: None))
    configured = settings(lms_database_url="postgresql://lms.invalid/x", lms_test_programmes="")
    assert factory.build_orchestrator(configured, dry_run=True).lms_matching is None
    assert factory.build_orchestrator(settings(), dry_run=False).lms_matching is None
    assert factory.build_orchestrator(configured, dry_run=False).lms_matching is not None
