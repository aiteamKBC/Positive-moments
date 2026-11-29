"""
Operations-side refresh of the saved LMS match decisions that LMS attendance reads.

WHY (2026-11-29)
----------------
`app/attendance/lms_source.py` reads ONLY a lecture's saved, current, VERIFIED decision
in public.bunny_lms_match_evaluations. Until now the only writer was the Bunny
Publisher planner (`Planner._match`). The Publisher was stopped on 2026-11-26 and must
stay stopped, so from 27 Nov no decision was saved and every Operations lecture kept
`LMS_NO_SAVED_MATCH` / "Waiting for attendance source", although the LMS held the
register.

WHAT THIS DOES
--------------
Exactly what `Planner._match` does for decisions, for the Operations cycle's own window:
`load_lectures` -> `LmsOccurrenceSource.load(window_for(...))` -> `lms_service.evaluate`
-> `lms_service.persist`. Same functions, same rule (meeting_key_start_v2), same tables,
and the SAME configuration as the Publisher: LMS_DATABASE_URL and
PUBLISHER_LMS_TEST_PROGRAMMES from the single backend/.env, so both writers decide
identically by construction. Nothing here matches anything itself; it only calls the
existing matcher. LMS-side coverage (bunny_lms_occurrence_coverage) is a Publishing
report and is deliberately not touched. `record()` already takes per-lecture and
per-occurrence advisory locks, so a Publisher running the same matcher later is safe.

CONFIGURATION
-------------
On when LMS_DATABASE_URL is set. The scheduler already reads it: Teams discovery uses
it for LMS module titles (app/orchestration/factory.py `_lms_repository`; every
production scheduler discovery run reports lms_module_source LOADED), so this adds no
new connection target and changes nothing in discovery. Refused (not run) when
PUBLISHER_LMS_TEST_PROGRAMMES is absent from the environment: the list changes
decisions (production excludes "Final Test"), so an absent list must never silently
produce decisions that differ from the Publisher's. Present-but-empty is a setting.

Decisions are written on their own short-lived autocommit connection, as the planner
does, so they are committed before attendance reads them, hold no lock for the rest
of the cycle, and survive a later cycle failure. Any failure is reported and the cycle
continues exactly as it did before (lectures keep waiting).
"""
from __future__ import annotations

import logging

from app.lms import service as lms_service
from app.lms.matching import MatchConfig
from app.lms.sources import LmsOccurrenceSource, load_lectures, window_for

log = logging.getLogger(__name__)

COMPLETED = "COMPLETED"
FAILED = "FAILED"
REFUSED_TEST_PROGRAMMES_UNSET = "REFUSED_TEST_PROGRAMMES_UNSET"


class OperationsLmsMatching:
    def __init__(self, *, connection_factory, lms_source, test_programmes: str | None):
        self.connection_factory = connection_factory      # () -> autocommit connection
        self.lms_source = lms_source                      # .load(window_start, window_end)
        self.test_programmes = test_programmes

    @classmethod
    def from_settings(cls, settings):
        """None unless LMS_DATABASE_URL and DATABASE_URL are both set."""
        url = getattr(settings, "lms_database_url", "") if settings else ""
        database_url = getattr(settings, "database_url", "") if settings else ""
        if not url or not database_url:
            return None
        from app.attendance.lms_source import register_connection_factory
        return cls(connection_factory=register_connection_factory(database_url),
                   lms_source=LmsOccurrenceSource(url),
                   test_programmes=getattr(settings, "lms_test_programmes", None))

    def refresh(self, date_from, date_to, lecture_ids=None) -> dict:
        if self.test_programmes is None:
            log.warning("operations lms matching refused: PUBLISHER_LMS_TEST_PROGRAMMES is not set")
            return {"status": REFUSED_TEST_PROGRAMMES_UNSET}
        config = MatchConfig.from_text(self.test_programmes)
        try:
            with self.connection_factory() as connection:
                lectures = load_lectures(connection, date_from, date_to)
                if lecture_ids is not None:
                    scope = {str(i) for i in lecture_ids}
                    lectures = [lecture for lecture in lectures if lecture.lecture_id in scope]
                if not lectures:
                    return {"status": COMPLETED, "lectures": 0, "recorded": {}, "summary": {}}
                snapshot = self.lms_source.load(*window_for(date_from, date_to))
                results = lms_service.evaluate(lectures, snapshot, config)
                recorded = lms_service.persist(connection, lectures, results)
        except Exception as exc:  # noqa: BLE001 - the cycle continues; lectures keep waiting
            code = getattr(exc, "code", type(exc).__name__)
            log.warning("operations lms matching failed: %s", code)
            return {"status": FAILED, "error": code}
        return {"status": COMPLETED, "lectures": len(results), "recorded": recorded,
                "summary": lms_service.summarize(results)["by_status"]}
