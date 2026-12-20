"""Report submission outcomes back to Canopy.

Reporting never raises: if it fails, a warning is logged and the attempt's
report_failed is set, which makes the CLI exit non-zero. The outcome is already
persisted locally, so `broker resume` can report it again.

Contract status values (the ONLY values the server accepts):
  "accepted"   — entity was accepted by ENA
  "rejected"   — entity was rejected by ENA
  "submitting" — entity has been posted to ENA but outcome is not yet confirmed
                 (maps to our internal SUBMITTED checkpoint status)

Only entities in SUCCEEDED, FAILED, or SUBMITTED states are included in the
report.  PENDING entities have never been attempted; SKIPPED entities were
dry-run only — neither should be reported to Canopy.
"""

from __future__ import annotations

import logging

from broker.clients.canopy import CanopyClient
from broker.enums import EntitySubmissionStatus
from broker.models.attempt import AttemptState
from broker.models.canopy import ReportBatchPayload, ReportResult

logger = logging.getLogger(__name__)

# Internal status → contract status
_STATUS_MAP: dict[EntitySubmissionStatus, str] = {
    EntitySubmissionStatus.SUCCEEDED: "accepted",
    EntitySubmissionStatus.FAILED: "rejected",
    EntitySubmissionStatus.SUBMITTED: "submitting",
}

# Only entities in these states have a meaningful outcome to report
_REPORTABLE_STATUSES = frozenset(_STATUS_MAP.keys())


class ReportService:
    def __init__(self, canopy_client: CanopyClient, enabled: bool = True) -> None:
        self._canopy = canopy_client
        self._enabled = enabled

    @property
    def enabled(self) -> bool:
        return self._enabled

    def report_attempt(self, attempt: AttemptState) -> bool:
        """Batch-report the outcomes of an attempt that Canopy doesn't have yet.

        Collects every entity that is in SUCCEEDED, FAILED, or SUBMITTED state
        and sends them in a single POST /broker/reports/{attempt_id}.

        Entities that are PENDING (never attempted) or SKIPPED (dry-run) are
        excluded — they have no meaningful outcome to report.

        This method is intended to be called from a ``finally`` block so that
        Canopy always learns the outcome regardless of whether an exception is
        propagating.  It never raises.  Returns False if the report failed, and
        sets attempt.report_failed to match.
        """
        attempt.report_failed = False
        if attempt.attempt_id is None:
            return True
        if not self._enabled:
            logger.info(
                "Skipping Canopy outcome report for attempt %s because broker is running in dev mode",
                attempt.attempt_id,
            )
            return True

        results: list[ReportResult] = []
        final = []  # the reported entities whose outcome won't change

        for entity in attempt.all_entities_flat():
            if entity.status not in _REPORTABLE_STATUSES or entity.reported:
                continue
            if entity.status != EntitySubmissionStatus.SUBMITTED:
                final.append(entity)

            contract_status = _STATUS_MAP[entity.status]

            results.append(
                ReportResult(
                    entity_type=entity.entity_type,
                    entity_id=entity.entity_id,
                    status=contract_status,
                    accession=entity.ena_accession,
                    secondary_accession=entity.biosample_accession,
                    tolid=entity.tolid,
                    message=(
                        "Submission accepted"
                        if entity.status == EntitySubmissionStatus.SUCCEEDED
                        else entity.error_message
                    ),
                    errors=(
                        [entity.error_message]
                        if entity.error_message
                        and entity.status == EntitySubmissionStatus.FAILED
                        else []
                    ),
                )
            )

        if not results:
            logger.debug("No reportable entities for attempt %s — skipping report", attempt.attempt_id)
            return True

        logger.info(
            "Reporting %d outcome(s) to Canopy for attempt %s",
            len(results),
            attempt.attempt_id,
        )
        batch = ReportBatchPayload(tax_id=attempt.tax_id, results=results)
        accepted = self._canopy.report_outcome(attempt_id=attempt.claim_id, payload=batch)
        if accepted:
            for entity in final:
                entity.reported = True
        attempt.report_failed = not accepted
        return bool(accepted)
