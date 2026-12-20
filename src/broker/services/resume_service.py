"""Resume service — continue a previously interrupted submission attempt.

When a run ends, Canopy releases its claim, and it only accepts results for
records that are claimed. So resume claims them again before sending anything
to ENA:

  1. Report results Canopy never received under the old claim, which works if
     the run was killed and that claim is still open.
  2. Finalise the old claim, which releases its records.
  3. Claim, in one batch, every unfinished entity and every entity ENA accepted
     whose result Canopy still doesn't have.  If any can't be claimed (another
     run has it, or it was submitted since), stop: nothing has been sent to ENA.
  4. Submit the unfinished entities, with the data from the new claim.
  5. Report the results and finalise the new claim.

The state file keeps its original attempt ID.  hold_until_date is preserved.

The SUBMITTED state (a crash-safety checkpoint) is treated as non-terminal —
meaning if the process died between writing SUBMITTED and receiving the ENA
response, resume will re-POST. ENA alias idempotency guarantees the same
alias returns the same accession rather than creating a duplicate.
"""

from __future__ import annotations

import logging

import httpx

from broker.clients.canopy import CanopyClient
from broker.enums import AttemptMode, AttemptStatus, EntitySubmissionStatus, EntityType
from broker.errors import CanopyError, ResumeError
from broker.models.attempt import AttemptState, EntitySubmissionState
from broker.services.orchestrator import entity_from_claim
from broker.services.report_service import ReportService
from broker.services.submission_service import SubmissionService
from broker.storage.state_store import StateStore

logger = logging.getLogger(__name__)


class ResumeService:
    def __init__(
        self,
        state_store: StateStore,
        submission_service: SubmissionService,
        canopy_client: CanopyClient,
        report_service: ReportService,
    ) -> None:
        self._state_store = state_store
        self._submission_service = submission_service
        self._canopy = canopy_client
        self._report_service = report_service

    def resume(
        self,
        attempt_id: str,
        cli_overrides: dict[str, str] | None = None,
    ) -> AttemptState:
        """Load a persisted attempt and continue from where it left off.

        Args:
            attempt_id:    The attempt to resume.
            cli_overrides: Optional additional accession overrides (e.g. if
                           the user now has accessions they didn't before).

        Returns:
            The final AttemptState after all non-terminal entities are processed.

        Raises:
            AttemptNotFoundError: if the attempt ID is not in the state store.
            ResumeError: if the entities can't be claimed, or the attempt was
                started in the other mode (with or without --prod).
        """
        attempt = self._state_store.load(attempt_id)
        logger.info(
            "Resuming attempt %s (mode=%s, status=%s)",
            attempt_id,
            attempt.mode,
            attempt.status,
        )
        self._check_same_mode(attempt)

        if attempt.status == AttemptStatus.COMPLETED and not self._unreported(attempt):
            logger.info("Attempt %s is already COMPLETED — nothing to do.", attempt_id)
            return attempt

        self._report_under_old_claim(attempt)
        self._canopy.finalise_claim(attempt.claim_id)

        unfinished = [e for e in attempt.all_entities_flat() if not e.is_terminal]
        to_claim = unfinished + self._unreported(attempt)
        if to_claim:
            self._claim(attempt, to_claim)
            try:
                self._submit(attempt, unfinished, cli_overrides or {})
            finally:
                # Always report and release the claim, even if an exception is live.
                self._report_service.report_attempt(attempt)
                self._state_store.save(attempt)
                self._canopy.finalise_claim(attempt.claim_id)
        else:
            attempt.report_failed = False  # Canopy now has everything

        attempt.status = attempt.compute_status()
        self._state_store.save(attempt)
        return attempt

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _check_same_mode(self, attempt: AttemptState) -> None:
        """Refuse to mix modes: without --prod, accessions come from ENA's test server.

        Resuming such an attempt with --prod would report them to Canopy as real.
        """
        started = attempt.reports_to_canopy
        if started is None or started == bool(self._report_service.enabled):
            return
        raise ResumeError(
            f"Attempt {attempt.attempt_id} was started {'with' if started else 'without'} --prod. "
            f"Resume it {'with' if started else 'without'} --prod too."
        )

    def _unreported(self, attempt: AttemptState) -> list[EntitySubmissionState]:
        """Entities ENA accepted whose result Canopy doesn't have."""
        if not self._report_service.enabled:
            return []
        return [
            e
            for e in attempt.all_entities_flat()
            if e.status == EntitySubmissionStatus.SUCCEEDED and e.reported is False
        ]

    def _report_under_old_claim(self, attempt: AttemptState) -> None:
        if not self._report_service.enabled:
            return
        waiting = [
            e
            for e in attempt.all_entities_flat()
            if e.status == EntitySubmissionStatus.SUCCEEDED and not e.reported
        ]
        if not waiting:
            return
        # Only accepted entities: the others are about to be submitted again.
        accepted = attempt.model_copy(update={"entities": {}})
        for entity in waiting:
            accepted.entities.setdefault(entity.entity_type, []).append(entity)
        if not self._report_service.report_attempt(accepted):
            for entity in waiting:
                if entity.reported is None:
                    # An older state file doesn't say. The run normally reported
                    # it, and claiming a record Canopy has as accepted would fail.
                    logger.warning(
                        "Can't tell whether Canopy has the result of %s %s (%s); check it there",
                        entity.entity_type,
                        entity.entity_id,
                        entity.ena_accession,
                    )
                    entity.reported = True
        self._state_store.save(attempt)

    def _claim(self, attempt: AttemptState, entities: list[EntitySubmissionState]) -> None:
        """Claim the entities, and put Canopy's current data on the unfinished ones."""

        def ids(entity_type: EntityType) -> list[str]:
            return [e.entity_id for e in entities if e.entity_type == entity_type]

        try:
            claim = self._canopy.claim_batch(
                project_ids=ids(EntityType.PROJECT),
                sample_ids=ids(EntityType.SAMPLE),
                experiment_ids=ids(EntityType.EXPERIMENT),
                run_ids=ids(EntityType.RUN),
            )
        except (CanopyError, httpx.TransportError) as exc:
            raise ResumeError(
                f"Attempt {attempt.attempt_id} was not resumed, and nothing was sent to ENA: "
                f"its entities could not be claimed from Canopy ({exc}). If another run has "
                "them, wait for it to finish; if they were submitted since, use "
                "`broker submit` for the rest."
            ) from exc

        attempt.canopy_attempt_id = claim.attempt_id
        claimed = {(ce.type, ce.id): ce for ce in claim.entities}
        missing = [e for e in entities if (e.entity_type, e.entity_id) not in claimed]
        if claim.attempt_id is None or missing:
            if claim.attempt_id is not None:
                self._canopy.finalise_claim(claim.attempt_id)
            raise ResumeError(
                f"Attempt {attempt.attempt_id} was not resumed, and nothing was sent to ENA: "
                f"Canopy did not return {len(missing)} of the {len(entities)} entities claimed."
            )

        for entity in entities:
            entity.reported = False
            if entity.is_terminal:
                continue  # accepted by ENA; only its report is missing
            current = entity_from_claim(
                claimed[(entity.entity_type, entity.entity_id)], claim, attempt.tax_id
            )
            entity.status = EntitySubmissionStatus.PENDING
            entity.error_message = None
            entity.raw_payload = current.raw_payload
            for field in (
                "project_id",
                "sample_id",
                "project_accession",
                "sample_accession",
                "experiment_accession",
            ):
                if getattr(current, field):
                    setattr(entity, field, getattr(current, field))
        self._state_store.save(attempt)
        logger.info(
            "Claimed %d entities again for attempt %s (Canopy attempt %s)",
            len(entities),
            attempt.attempt_id,
            attempt.claim_id,
        )

    def _submit(
        self,
        attempt: AttemptState,
        entities: list[EntitySubmissionState],
        cli_overrides: dict[str, str],
    ) -> None:
        # Same rule as the original submission: bulk attempts may take
        # prerequisites from state, targeted attempts may not.
        allow_state_fallback = attempt.mode == AttemptMode.BULK
        for entity in entities:  # already in dependency order
            logger.info("Resuming %s %s", entity.entity_type, entity.entity_id)
            self._submission_service.submit_entity(
                entity=entity,
                attempt_state=attempt,
                cli_overrides=cli_overrides,
                allow_state_fallback=allow_state_fallback,
            )
