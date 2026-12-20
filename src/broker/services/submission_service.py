"""Single-entity submission lifecycle.

Checkpoint ordering guarantee (crash-safe):
  1. Validate prerequisites → raise PrerequisiteMissingError if missing
  2. Mark entity SUBMITTED → save state  ← crash here = re-POST on resume (safe: see step 4)
  3. Build ENA XML via TransformService
  4. POST to ENAClient  ← never raises; returns ENASubmissionResult
     If ENA already has the record, it refuses the ADD and gives its accession.
     Then send the same data as a MODIFY, which keeps the accession.
  5. Save raw receipt to ReceiptStore
  6. Mark SUCCEEDED or FAILED → save state  ← local outcome is authoritative

Reporting to Canopy is NOT done here.  It is the orchestrator's responsibility
to batch-report all entity outcomes (and call /finalise) in a ``finally`` block
after the full run completes, so that Canopy always receives a complete picture
regardless of whether any entity failed or the process was interrupted.

Dry-run mode skips steps 3-6 and marks the entity SKIPPED after step 2.

ToLID requests are NOT part of this lifecycle.  They are handled separately
by ToLIDService, invoked via ``broker tolid request`` after submission.
"""

from __future__ import annotations

import logging
import re

from broker.clients.ena import ENAClient
from broker.enums import EntityType, SubmissionMode
from broker.errors import PrerequisiteMissingError
from broker.models.attempt import AttemptState, EntitySubmissionState
from broker.models.ena import ENASubmissionResult
from broker.services.prerequisite_validation import PrerequisiteValidator
from broker.services.receipt_parser import ReceiptParser
from broker.services.transform_service import TransformService
from broker.storage.receipt_store import ReceiptStore
from broker.storage.state_store import StateStore

logger = logging.getLogger(__name__)

# Entity types for which a HOLD date applies
_HOLD_APPLIES_TO = {EntityType.PROJECT, EntityType.SAMPLE}
_ENA_PROJECT_TITLE_MIN_LENGTH = 20

# ENA's refusal of an ADD whose alias this account has already used
_ALREADY_EXISTS = re.compile(
    r'alias: "(?P<alias>[^"]+)".*already exists in the submission account '
    r'with accession: "(?P<accession>[A-Z0-9]+)"',
    re.DOTALL,
)


class SubmissionService:
    def __init__(
        self,
        ena_client: ENAClient,
        transform_service: TransformService,
        prerequisite_validator: PrerequisiteValidator,
        receipt_parser: ReceiptParser,
        state_store: StateStore,
        receipt_store: ReceiptStore,
    ) -> None:
        self._ena = ena_client
        self._transform = transform_service
        self._prereq_validator = prerequisite_validator
        self._receipt_parser = receipt_parser
        self._state_store = state_store
        self._receipt_store = receipt_store

    def submit_entity(
        self,
        entity: EntitySubmissionState,
        attempt_state: AttemptState,
        cli_overrides: dict[str, str] | None = None,
        allow_state_fallback: bool = True,
    ) -> EntitySubmissionState:
        """Execute the full submission lifecycle for one entity.

        Args:
            entity:              The entity to submit. Modified in place.
            attempt_state:       Full attempt state. Modified and saved after each step.
            cli_overrides:       Accession values from CLI flags (highest priority).
            allow_state_fallback: Whether to fall back to state-store for prerequisite
                                  resolution. False in targeted/partial mode.

        Returns:
            The updated entity state.
        """
        if cli_overrides is None:
            cli_overrides = {}

        submission_mode = attempt_state.submission_mode

        # Step 1: Resolve prerequisites
        # Raises PrerequisiteMissingError immediately — nothing is persisted yet.
        self._prereq_validator.resolve_prerequisites(
            entity=entity,
            attempt_state=attempt_state,
            cli_overrides=cli_overrides,
            allow_state_fallback=allow_state_fallback,
        )

        validation_errors = self._validate_entity_for_submission(entity)
        if validation_errors:
            error = "; ".join(validation_errors)
            entity.mark_failed(error)
            logger.warning(
                "Local validation failed: %s %s — %s",
                entity.entity_type,
                entity.entity_id,
                error,
            )
            self._state_store.save(attempt_state)
            return entity

        # Step 2: Checkpoint — mark SUBMITTED and save.
        # If the process crashes after this point and before step 6,
        # resume will see SUBMITTED (non-terminal) and re-POST.
        # If ENA had already accepted it, step 4 updates that record instead.
        entity.mark_submitted()
        self._state_store.save(attempt_state)

        # Step 3: Build ENA XML
        entity_xml = self._build_entity_xml(entity, attempt_state)

        # HOLD applies to projects and samples only
        hold_until_date = (
            attempt_state.hold_until_date
            if entity.entity_type in _HOLD_APPLIES_TO
            else None
        )
        submission_xml = self._transform.build_submission_xml(
            hold_until_date=hold_until_date
        )

        if submission_mode == SubmissionMode.DRY_RUN:
            logger.info(
                "[DRY RUN] Would submit %s %s", entity.entity_type, entity.entity_id
            )
            entity.mark_skipped()
            self._state_store.save(attempt_state)
            return entity

        # Step 4: POST to ENA — never raises
        logger.info("Submitting %s %s to ENA", entity.entity_type, entity.entity_id)
        logger.debug(
            "Submission XML for %s %s:\n%s",
            entity.entity_type,
            entity.entity_id,
            submission_xml,
        )
        logger.debug(
            "Entity XML for %s %s:\n%s",
            entity.entity_type,
            entity.entity_id,
            entity_xml,
        )
        if entity.entity_type == EntityType.SAMPLE:
            logger.info(
                "Sample XML for sample %s:\n%s",
                entity.entity_id,
                entity_xml,
            )
        result = self._dispatch_to_ena(entity, submission_xml, entity_xml)

        existing_accession = self._existing_accession(entity_xml, result)
        if existing_accession:
            # It was edited after ENA accepted it, or an earlier run stopped
            # before recording the result.
            logger.info(
                "ENA already has %s %s as %s; updating it",
                entity.entity_type,
                entity.entity_id,
                existing_accession,
            )
            self._receipt_store.save(
                attempt_id=attempt_state.attempt_id,
                entity_type=entity.entity_type,
                entity_id=entity.entity_id,
                raw_receipt=result.raw_receipt,
            )
            entity_xml = self._build_entity_xml(
                entity, attempt_state, existing_accession=existing_accession
            )
            # No HOLD: an update must not change when the record is released.
            submission_xml = self._transform.build_submission_xml(action="MODIFY")
            result = self._dispatch_to_ena(entity, submission_xml, entity_xml)

        # Step 5: Persist raw receipt verbatim
        self._receipt_store.save(
            attempt_id=attempt_state.attempt_id,
            entity_type=entity.entity_type,
            entity_id=entity.entity_id,
            raw_receipt=result.raw_receipt,
        )

        # Step 6: Update entity state based on result and save
        if result.success and result.accessions:
            entity.mark_succeeded(
                ena_accession=result.accessions.primary_accession,
                biosample_accession=result.accessions.biosample_accession,
            )
            if result.accessions.biosample_accession is not None:
                logger.info(
                    "Succeeded: %s %s → %s",
                    entity.entity_type,
                    entity.entity_id,
                    result.accessions.biosample_accession,
                )
            else:
                logger.info(
                    "Succeeded: %s %s → %s",
                    entity.entity_type,
                    entity.entity_id,
                    result.accessions.primary_accession,
                )
        else:
            error = result.error_message or "ENA submission failed (no detail)"
            entity.mark_failed(error)
            logger.warning(
                "Failed: %s %s — %s",
                entity.entity_type,
                entity.entity_id,
                error,
            )
            logger.warning(
                "Submission XML for failed %s %s:\n%s",
                entity.entity_type,
                entity.entity_id,
                submission_xml,
            )
            logger.warning(
                "Entity XML for failed %s %s:\n%s",
                entity.entity_type,
                entity.entity_id,
                entity_xml,
            )
            if result.raw_receipt:
                logger.warning(
                    "ENA receipt for failed %s %s:\n%s",
                    entity.entity_type,
                    entity.entity_id,
                    result.raw_receipt,
                )

        self._state_store.save(attempt_state)
        return entity

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _validate_entity_for_submission(
        self,
        entity: EntitySubmissionState,
    ) -> list[str]:
        """Run lightweight local preflight checks before posting to ENA."""
        errors: list[str] = []
        data = entity.raw_payload
        """
        # I inferred this limit from the ENA schema for projects but instead we are just fixing taxon_id to all project titles for now
        if entity.entity_type == EntityType.PROJECT:
            title = data.get("title")
            if isinstance(title, str) and len(title) < _ENA_PROJECT_TITLE_MIN_LENGTH:
                errors.append(
                    "project.title is too short for ENA "
                    f"(len={len(title)}, min={_ENA_PROJECT_TITLE_MIN_LENGTH}, value={title!r})"
                )
        """
        if entity.entity_type == EntityType.EXPERIMENT:
            # Reject Illumina libraries with no pairing information
            if (
                data.get("platform", "") == "ILLUMINA"
                and data.get("library_layout") == None
            ):
                errors.append("library_layout is required for Illumina libraries.")
            # Reject experiments missing mandatory metadata fields
            if data.get("library_strategy") is None:
                errors.append("library_strategy is a required field. This should have been handled in the datamapper mapping config.")
            if data.get("library_source") is None:
                errors.append("library_source is a required field. This should have been handled in the datamapper mapping config.")
        return errors

    @staticmethod
    def _existing_accession(
        entity_xml: str, result: ENASubmissionResult
    ) -> str | None:
        """The accession ENA already has for this entity, if that is why it refused it."""
        if result.success:
            return None
        match = _ALREADY_EXISTS.search(result.error_message or "")
        if match and f'alias="{match["alias"]}"' in entity_xml:
            return match["accession"]
        return None

    def _build_entity_xml(
        self,
        entity: EntitySubmissionState,
        attempt_state: AttemptState,
        existing_accession: str | None = None,
    ) -> str:
        """Build the entity's XML; with existing_accession, as an update of that ENA record."""
        if existing_accession is None:
            return self._build_new_entity_xml(entity, attempt_state)
        if entity.entity_type == EntityType.SAMPLE and entity.raw_payload.get("tolid"):
            # A MODIFY replaces the whole record, so keep the ToLID that
            # `broker tolid` added after the sample was registered.
            attributes = list(entity.raw_payload.get("sample_attributes", []))
            if not any(str(a.get("tag", "")).lower() == "tolid" for a in attributes):
                attributes.append({"tag": "tolid", "value": entity.raw_payload["tolid"]})
            entity = entity.model_copy(
                update={"raw_payload": {**entity.raw_payload, "sample_attributes": attributes}}
            )
        return self._transform.with_accession(
            self._build_new_entity_xml(entity, attempt_state), existing_accession
        )

    def _build_new_entity_xml(
        self, entity: EntitySubmissionState, attempt_state: AttemptState
    ) -> str:
        """Route to the correct TransformService method based on entity type."""
        from broker.models.canopy import CanopyEntityPayload

        raw_payload = dict(entity.raw_payload)
        if (
            entity.entity_type == EntityType.SAMPLE
            and "tax_id" not in raw_payload
            and "taxon_id" not in raw_payload
            and attempt_state.tax_id
        ):
            raw_payload["tax_id"] = attempt_state.tax_id

        payload = CanopyEntityPayload(
            entity_id=entity.entity_id,
            entity_type=entity.entity_type,
            data=raw_payload,
            project_accession=entity.project_accession,
            sample_accession=entity.sample_accession,
            experiment_accession=entity.experiment_accession,
        )

        if entity.entity_type == EntityType.PROJECT:
            return self._transform.to_project_xml(payload)
        elif entity.entity_type == EntityType.SAMPLE:
            return self._transform.to_sample_xml(payload)
        elif entity.entity_type == EntityType.EXPERIMENT:
            self._require_resolved_accessions(
                entity,
                required_fields=["project_accession", "sample_accession"],
            )
            return self._transform.to_experiment_xml(
                payload,
                project_accession=entity.project_accession,
                sample_accession=entity.sample_accession,
            )
        elif entity.entity_type == EntityType.RUN:
            self._require_resolved_accessions(
                entity,
                required_fields=["experiment_accession"],
            )
            return self._transform.to_run_xml(
                payload,
                experiment_accession=entity.experiment_accession,
            )
        else:
            raise ValueError(f"Unknown entity type: {entity.entity_type}")

    @staticmethod
    def _require_resolved_accessions(
        entity: EntitySubmissionState,
        required_fields: list[str],
    ) -> None:
        """Fail explicitly if prerequisite resolution did not populate required accessions."""
        missing = [field for field in required_fields if not getattr(entity, field)]
        if missing:
            raise PrerequisiteMissingError(
                entity_type=str(entity.entity_type),
                entity_id=entity.entity_id,
                missing=missing,
            )

    def _dispatch_to_ena(
        self,
        entity: EntitySubmissionState,
        submission_xml: str,
        entity_xml: str,
    ):
        """Route to the correct ENAClient method."""
        dispatch = {
            EntityType.PROJECT: self._ena.submit_project,
            EntityType.SAMPLE: self._ena.submit_sample,
            EntityType.EXPERIMENT: self._ena.submit_experiment,
            EntityType.RUN: self._ena.submit_run,
        }
        method = dispatch[entity.entity_type]
        return method(entity.entity_id, submission_xml, entity_xml)
