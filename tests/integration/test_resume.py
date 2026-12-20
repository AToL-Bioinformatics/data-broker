"""Resume against a Canopy that enforces its claim rules.

Canopy accepts results only for records claimed by the attempt they are reported under, and refuses the whole
report otherwise. Resume used to report under the original attempt, which Canopy had already released, so the
results were lost.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import httpx
import pytest

from broker.enums import AttemptMode, AttemptStatus, EntitySubmissionStatus, EntityType
from broker.errors import CanopyError, ResumeError
from broker.models.attempt import AttemptState, EntitySubmissionState
from broker.models.canopy import CanopyEntity, ClaimResponse
from broker.services.report_service import ReportService
from broker.services.resume_service import ResumeService


class FakeCanopy:
    """Each record is released ("draft"), claimed by an attempt, or "accepted"."""

    def __init__(self, **records):
        self.records = records  # entity_id -> "draft" | attempt ID | "accepted"
        self.payload = {"title": "current"}
        self.down = False
        self.refuse_reports = False
        self.claims = 0
        self.accessions = {}

    def claim_batch(self, project_ids=(), sample_ids=(), experiment_ids=(), run_ids=()):
        if self.down:
            raise httpx.ConnectError("down")
        ids = [(EntityType.PROJECT, i) for i in project_ids]
        ids += [(EntityType.SAMPLE, i) for i in sample_ids]
        assert not experiment_ids and not run_ids
        for _, i in ids:
            if self.records[i] != "draft":
                raise CanopyError(404, f"No claimable submission found for {i}")
        self.claims += 1
        for _, i in ids:
            self.records[i] = f"claim-{self.claims}"
        return ClaimResponse(
            attempt_id=f"claim-{self.claims}",
            entities=[CanopyEntity(type=t, id=i, payload=self.payload) for t, i in ids],
        )

    def report_outcome(self, attempt_id, payload):
        if self.down or self.refuse_reports:
            return False
        if any(self.records[r.entity_id] != attempt_id for r in payload.results):
            return False
        for r in payload.results:
            if r.status != "submitting":
                self.records[r.entity_id] = "accepted" if r.status == "accepted" else "draft"
                self.accessions[r.entity_id] = r.accession
        return True

    def finalise_claim(self, attempt_id):
        if not self.down:
            for i, state in self.records.items():
                if state == attempt_id:
                    self.records[i] = "draft"


class FakeENA:
    """Stands in for SubmissionService: accepts everything, unless told to raise."""

    def __init__(self):
        self.sent = []
        self.error = None

    def submit_entity(self, entity, attempt_state, cli_overrides, allow_state_fallback):
        if self.error:
            raise self.error
        self.sent.append((entity.entity_id, entity.raw_payload["title"]))
        entity.mark_succeeded(f"ACC-{entity.entity_id}")


@pytest.fixture
def ena():
    return FakeENA()


def saved_attempt(store, *, project="succeeded", reported=False, **kw):
    """Attempt "old": project p1, as given, and sample s1, never submitted."""
    attempt = AttemptState(
        **{
            "attempt_id": "old",
            "tax_id": "9606",
            "mode": AttemptMode.BULK,
            "status": AttemptStatus.IN_PROGRESS,
            "reports_to_canopy": True,
            **kw,
        }
    )
    for entity_type, entity_id in ((EntityType.PROJECT, "p1"), (EntityType.SAMPLE, "s1")):
        attempt.entities[entity_type].append(
            EntitySubmissionState(
                entity_id=entity_id,
                entity_type=entity_type,
                raw_payload={"title": "saved"},
                reported=False,
            )
        )
    p1 = attempt.entities[EntityType.PROJECT][0]
    if project == "succeeded":
        p1.mark_succeeded("ACC-p1")
    else:
        p1.mark_failed("ENA unreachable")
    p1.reported = reported
    store.save(attempt)
    return attempt


def resume(store, canopy, ena, *, prod=True):
    service = ResumeService(store, ena, canopy, ReportService(canopy, enabled=prod))
    return service.resume("old")


def test_results_reach_canopy_after_the_old_claim_was_released(tmp_state_store, ena):
    canopy = FakeCanopy(p1="draft", s1="draft")
    saved_attempt(tmp_state_store, project="failed", reported=True)

    attempt = resume(tmp_state_store, canopy, ena)

    assert canopy.records == {"p1": "accepted", "s1": "accepted"}
    assert attempt.status == AttemptStatus.COMPLETED
    assert not attempt.report_failed


def test_the_current_canopy_data_is_sent(tmp_state_store, ena):
    """Canopy records the claimed payload as what ENA has, so that is what must be sent."""
    canopy = FakeCanopy(p1="accepted", s1="draft")
    saved_attempt(tmp_state_store, reported=True)

    resume(tmp_state_store, canopy, ena)

    assert ena.sent == [("s1", "current")]


def test_a_killed_run_whose_claim_is_still_open(tmp_state_store, ena):
    canopy = FakeCanopy(p1="old", s1="old")
    saved_attempt(tmp_state_store)

    resume(tmp_state_store, canopy, ena)

    assert canopy.records == {"p1": "accepted", "s1": "accepted"}
    assert [i for i, _ in ena.sent] == ["s1"]


def test_an_accepted_result_whose_report_failed_is_reported_without_resubmitting(
    tmp_state_store, ena
):
    canopy = FakeCanopy(p1="draft", s1="draft")
    saved_attempt(tmp_state_store)

    resume(tmp_state_store, canopy, ena)

    assert canopy.accessions["p1"] == "ACC-p1"
    assert [i for i, _ in ena.sent] == ["s1"]


def test_a_completed_attempt_with_a_failed_report_can_be_resumed(tmp_state_store, ena):
    canopy = FakeCanopy(p1="draft", s1="draft")
    saved_attempt(tmp_state_store, project="failed")
    canopy.refuse_reports = True
    first = resume(tmp_state_store, canopy, ena)
    assert first.status == AttemptStatus.COMPLETED
    assert first.report_failed
    sent = list(ena.sent)

    canopy.refuse_reports = False
    second = resume(tmp_state_store, canopy, ena)

    assert canopy.records == {"p1": "accepted", "s1": "accepted"}
    assert not second.report_failed
    assert ena.sent == sent


@pytest.mark.parametrize("state", ["another-run", "accepted"])
def test_nothing_is_sent_if_an_entity_cannot_be_claimed(tmp_state_store, ena, state):
    canopy = FakeCanopy(p1="accepted", s1=state)
    saved_attempt(tmp_state_store, reported=True)

    with pytest.raises(ResumeError, match="nothing was sent to ENA"):
        resume(tmp_state_store, canopy, ena)

    assert ena.sent == []
    assert canopy.records["s1"] == state


def test_nothing_is_sent_if_canopy_is_down(tmp_state_store, ena):
    canopy = FakeCanopy(p1="draft", s1="draft")
    canopy.down = True
    saved_attempt(tmp_state_store, project="failed")

    with pytest.raises(ResumeError):
        resume(tmp_state_store, canopy, ena)

    assert ena.sent == []


def test_the_new_claim_is_released_after_an_error_and_resume_works_again(tmp_state_store, ena):
    canopy = FakeCanopy(p1="accepted", s1="draft")
    saved_attempt(tmp_state_store, reported=True)
    ena.error = RuntimeError("crash")
    with pytest.raises(RuntimeError):
        resume(tmp_state_store, canopy, ena)
    assert canopy.records["s1"] == "draft"

    ena.error = None
    resume(tmp_state_store, canopy, ena)

    assert canopy.records["s1"] == "accepted"


def test_an_unretried_failure_is_not_reported_again(tmp_state_store, ena):
    """A failure from the first run must not reach Canopy as a rejection of the new claim."""
    canopy = FakeCanopy(p1="draft", s1="draft")
    saved_attempt(tmp_state_store, project="failed", reported=True)
    ena.error = RuntimeError("crash")

    with pytest.raises(RuntimeError):
        resume(tmp_state_store, canopy, ena)

    assert canopy.accessions == {}


@pytest.mark.parametrize("started_with_prod", [True, False])
def test_an_attempt_is_not_resumed_in_the_other_mode(tmp_state_store, ena, started_with_prod):
    """Without --prod, accessions are from ENA's test server and must not reach Canopy."""
    canopy = FakeCanopy(p1="draft", s1="draft")
    saved_attempt(tmp_state_store, reports_to_canopy=started_with_prod)

    with pytest.raises(ResumeError, match="--prod"):
        resume(tmp_state_store, canopy, ena, prod=not started_with_prod)

    assert ena.sent == []
    assert canopy.records == {"p1": "draft", "s1": "draft"}


def test_without_prod_nothing_is_reported(tmp_state_store, ena):
    canopy = FakeCanopy(p1="draft", s1="draft")
    saved_attempt(tmp_state_store, reports_to_canopy=False)

    attempt = resume(tmp_state_store, canopy, ena, prod=False)

    assert attempt.status == AttemptStatus.COMPLETED
    assert canopy.accessions == {}
    assert canopy.records == {"p1": "draft", "s1": "draft"}


def test_an_older_state_file_can_be_resumed(tmp_state_store, ena):
    """It doesn't say what was reported; its accepted entities normally were."""
    canopy = FakeCanopy(p1="accepted", s1="draft")
    saved_attempt(tmp_state_store, reported=None, reports_to_canopy=None)

    resume(tmp_state_store, canopy, ena)

    assert canopy.records == {"p1": "accepted", "s1": "accepted"}


def test_a_failed_report_makes_the_command_fail(monkeypatch):
    from typer.testing import CliRunner

    from broker import cli

    attempt = AttemptState(
        attempt_id="a1",
        mode=AttemptMode.BULK,
        status=AttemptStatus.COMPLETED,
        report_failed=True,
    )
    monkeypatch.setattr(
        cli, "_build_resume_service", lambda prod: MagicMock(resume=lambda *a, **k: attempt)
    )

    result = CliRunner().invoke(cli.app, ["resume", "--attempt-id", "a1", "--prod"])

    assert result.exit_code == 1


def test_reported_is_recorded_only_for_accepted_reports(tmp_state_store):
    attempt = saved_attempt(tmp_state_store)
    p1 = attempt.entities[EntityType.PROJECT][0]
    canopy = FakeCanopy(p1="someone-else", s1="draft")

    assert ReportService(canopy).report_attempt(attempt) is False
    assert attempt.report_failed and p1.reported is False

    canopy.records["p1"] = "old"
    assert ReportService(canopy).report_attempt(attempt) is True
    assert not attempt.report_failed and p1.reported is True
    assert p1.status == EntitySubmissionStatus.SUCCEEDED
