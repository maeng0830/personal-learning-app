"""인증된 호출자가 소유한 명시적 트랜잭션에서 지식을 반영합니다. 직접 commit하지 않습니다."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.knowledge import (
    MANIFEST_ID_PATTERN,
    ExportScope,
    ValidatedExport,
)
from personal_learning_app.knowledge_models import (
    KnowledgeBlock,
    KnowledgeClaim,
    KnowledgeClaimSource,
    KnowledgeClaimVersion,
    KnowledgeConcept,
    KnowledgeConceptVersion,
    KnowledgeImport,
    KnowledgeImportSource,
    KnowledgeScope,
    KnowledgeSourceSnapshot,
    KnowledgeVault,
    KnowledgeVerification,
)

IMPORT_LEASE = timedelta(seconds=30)
ADAPTER_VERSION = "direct-v1"


class KnowledgeImportError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ImportTicket:
    scope: ExportScope
    manifest_id: str
    configuration_version: int
    token: UUID
    started_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class ImportResult:
    import_id: UUID
    outcome: str
    export_revision: int
    head_import_id: UUID
    head_revision: int
    sync_state: str
    changes: dict


def _clock(session: Session) -> datetime:
    with session.no_autoflush:
        return session.scalar(select(func.clock_timestamp())).astimezone(UTC)


def _scope(session: Session, key: str) -> KnowledgeScope:
    row = session.scalar(
        select(KnowledgeScope)
        .where(KnowledgeScope.scope_key == key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise KnowledgeImportError("SCOPE_NOT_FOUND")
    return row


def _mapping(row: KnowledgeScope) -> ExportScope:
    return ExportScope(
        scope_key=row.scope_key,
        vault_id=row.vault_id,
        scope_id=row.scope_id,
        relative_dir=row.relative_dir,
    )


def _clear_lease(row: KnowledgeScope) -> None:
    row.lease_token = row.lease_expires_at = row.lease_manifest_id = None
    row.lease_previous_state = row.lease_previous_requires_new_revision = None


def register_scope(
    session: Session, mapping: ExportScope, *, enabled: bool = True
) -> KnowledgeScope:
    require_transaction(session)
    if type(enabled) is not bool:
        raise KnowledgeImportError("INVALID_INPUT")
    with session.begin_nested():
        session.execute(
            insert(KnowledgeVault).values(vault_id=mapping.vault_id).on_conflict_do_nothing()
        )
        key = session.scalar(
            insert(KnowledgeScope)
            .values(**mapping.model_dump(), enabled=enabled)
            .on_conflict_do_nothing()
            .returning(KnowledgeScope.scope_key)
        )
        if key is None:
            raise KnowledgeImportError("CONFIGURATION_CONFLICT")
    return session.get(KnowledgeScope, key)


def update_scope(
    session: Session,
    scope_key: str,
    *,
    expected_configuration_version: int,
    enabled: bool | None = None,
    relative_dir: str | None = None,
) -> KnowledgeScope:
    require_transaction(session)
    row = _scope(session, scope_key)
    if type(expected_configuration_version) is not int or expected_configuration_version < 1:
        raise KnowledgeImportError("INVALID_INPUT")
    if row.configuration_version != expected_configuration_version:
        raise KnowledgeImportError("CONFIGURATION_CONFLICT")
    if (enabled is None and relative_dir is None) or (
        enabled is not None and type(enabled) is not bool
    ):
        raise KnowledgeImportError("INVALID_INPUT")
    path_changed = relative_dir is not None and relative_dir != row.relative_dir
    if path_changed:
        try:
            ExportScope.model_validate({**_mapping(row).model_dump(), "relative_dir": relative_dir})
        except ValidationError:
            raise KnowledgeImportError("INVALID_INPUT") from None
        if row.enabled:
            raise KnowledgeImportError("CONFIGURATION_CONFLICT")
    enabled_changed = enabled is not None and enabled != row.enabled
    if path_changed or enabled_changed:
        row.configuration_version += 1
        if path_changed or row.lease_token is not None:
            row.sync_state = "BLOCKED"
            _clear_lease(row)
        if path_changed:
            row.relative_dir = relative_dir
        if enabled is not None:
            row.enabled = enabled
    session.flush()
    return row


def start_import(session: Session, manifest_id: str) -> ImportTicket:
    require_transaction(session)
    if not isinstance(manifest_id, str) or not re.fullmatch(MANIFEST_ID_PATTERN, manifest_id):
        raise KnowledgeImportError("INVALID_INPUT")
    row = _scope(session, manifest_id.split("-", 1)[0])
    if not row.enabled:
        raise KnowledgeImportError("SCOPE_DISABLED")
    now = _clock(session)
    if row.lease_token is not None and row.lease_expires_at > now:
        raise KnowledgeImportError("IMPORT_IN_PROGRESS")
    previous_state = "BLOCKED" if row.lease_token is not None else row.sync_state
    known = session.scalar(
        select(KnowledgeImport.id).where(KnowledgeImport.manifest_id == manifest_id)
    )
    ticket = ImportTicket(
        scope=_mapping(row),
        manifest_id=manifest_id,
        configuration_version=row.configuration_version,
        token=uuid4(),
        started_at=now,
        expires_at=now + IMPORT_LEASE,
    )
    row.lease_previous_state = previous_state
    row.lease_previous_requires_new_revision = row.requires_new_revision
    row.requires_new_revision = row.requires_new_revision or known is None
    row.lease_token, row.lease_expires_at = ticket.token, ticket.expires_at
    row.lease_manifest_id = manifest_id
    row.sync_state = "SYNCING"
    session.flush()
    return ticket


def fail_import(session: Session, ticket: ImportTicket, code: str) -> bool:
    """실패한 작업의 점유만 종료합니다. 오래된 요청은 현재 상태를 바꾸지 못합니다."""
    require_transaction(session)
    row = _scope(session, ticket.scope.scope_key)
    if row.lease_token != ticket.token or row.configuration_version != ticket.configuration_version:
        return False
    expired = row.lease_expires_at <= _clock(session)
    known = session.scalar(
        select(KnowledgeImport).where(KnowledgeImport.manifest_id == ticket.manifest_id)
    )
    historical = known is not None and known.id != row.current_import_id
    if not expired and (historical or code == "STALE_REVISION"):
        row.sync_state = row.lease_previous_state
        row.requires_new_revision = row.lease_previous_requires_new_revision
    else:
        row.sync_state = "BLOCKED"
        row.last_error_code = (
            code if re.fullmatch(r"[A-Z][A-Z_]{0,63}", code) else "IMPORT_UNAVAILABLE"
        )
    _clear_lease(row)
    session.flush()
    return True


def _identities(session, model, id_name, scope, incoming):
    column = getattr(model, id_name)
    return {
        getattr(row, id_name): row
        for row in session.scalars(
            select(model)
            .where(
                model.vault_id == scope.vault_id,
                or_(column.in_(incoming), model.owner_scope_key == scope.scope_key),
            )
            .order_by(column)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }


def _versions(session, model, id_name, identities):
    keys = [
        (row.current_import_id, row.vault_id, getattr(row, id_name))
        for row in identities.values()
        if row.current_import_id is not None
    ]
    return (
        {
            getattr(row, id_name): row
            for row in session.scalars(
                select(model).where(
                    tuple_(model.import_id, model.vault_id, getattr(model, id_name)).in_(keys)
                )
            )
        }
        if keys
        else {}
    )


def _changes(rows, versions, data, scope_key):
    return {
        "added": sum(key not in rows for key in data),
        "changed": sum(
            key in rows
            and (
                rows[key].owner_scope_key != scope_key
                or key not in versions
                or versions[key].data != value
            )
            for key, value in data.items()
        ),
        "deactivated": sum(
            row.owner_scope_key == scope_key and key not in data for key, row in rows.items()
        ),
    }


def _save_history(session, ticket, validated, import_id, concepts, claims, old_claim_versions):
    vault = ticket.scope.vault_id
    snapshot = validated.snapshot
    sources = {s.source_snapshot_id: s.model_dump(mode="json") for s in snapshot.source_snapshots}
    existing_sources = {
        s.source_snapshot_id: s
        for s in session.scalars(
            select(KnowledgeSourceSnapshot).where(
                KnowledgeSourceSnapshot.vault_id == vault,
                KnowledgeSourceSnapshot.source_snapshot_id.in_(sources),
            )
        )
    }
    for key, value in sources.items():
        if key in existing_sources and existing_sources[key].data != value:
            raise KnowledgeImportError("EXPORT_INVALID")

    revisions = {key: value["verification"]["revision"] for key, value in claims.items()}
    maxima = dict(
        session.execute(
            select(KnowledgeVerification.claim_id, func.max(KnowledgeVerification.revision))
            .where(
                KnowledgeVerification.vault_id == vault, KnowledgeVerification.claim_id.in_(claims)
            )
            .group_by(KnowledgeVerification.claim_id)
        ).all()
    )
    existing_verifications = {
        (v.claim_id, v.revision): v
        for v in session.scalars(
            select(KnowledgeVerification).where(
                KnowledgeVerification.vault_id == vault,
                tuple_(KnowledgeVerification.claim_id, KnowledgeVerification.revision).in_(
                    list(revisions.items())
                ),
            )
        )
    }
    record_ids = [
        value["verification"]["record_id"]
        for value in claims.values()
        if value["verification"]["record_id"]
    ]
    records = {
        v.record_id: (v.claim_id, v.revision)
        for v in session.scalars(
            select(KnowledgeVerification).where(
                KnowledgeVerification.vault_id == vault,
                KnowledgeVerification.record_id.in_(record_ids),
            )
        )
    }
    for key, value in claims.items():
        verification = value["verification"]
        revision = verification["revision"]
        prior = existing_verifications.get((key, revision))
        old = old_claim_versions.get(key)
        if (
            revision < maxima.get(key, -1)
            or (
                old is not None
                and old.content_hash != value["claim_content_hash"]
                and revision <= maxima.get(key, -1)
            )
            or (prior is not None and prior.data != verification)
            or (
                verification["record_id"] in records
                and records[verification["record_id"]] != (key, revision)
            )
        ):
            raise KnowledgeImportError("VERIFICATION_CONFLICT")

    for key, value in sources.items():
        if key not in existing_sources:
            session.add(KnowledgeSourceSnapshot(vault_id=vault, source_snapshot_id=key, data=value))
    for key, value in claims.items():
        verification = value["verification"]
        if (key, verification["revision"]) not in existing_verifications:
            session.add(
                KnowledgeVerification(
                    vault_id=vault,
                    claim_id=key,
                    revision=verification["revision"],
                    record_id=verification["record_id"],
                    status=verification["status"],
                    content_hash=verification["claim_content_hash"],
                    data=verification,
                )
            )
    session.flush()
    session.add_all(
        [
            KnowledgeImportSource(import_id=import_id, vault_id=vault, source_snapshot_id=key)
            for key in sources
        ]
    )
    session.add_all(
        [
            KnowledgeConceptVersion(import_id=import_id, vault_id=vault, concept_id=key, data=value)
            for key, value in concepts.items()
        ]
    )
    session.flush()
    session.add_all(
        [
            KnowledgeClaimVersion(
                import_id=import_id,
                vault_id=vault,
                claim_id=key,
                concept_id=value["concept_id"],
                verification_revision=value["verification"]["revision"],
                content_hash=value["claim_content_hash"],
                data=value,
            )
            for key, value in claims.items()
        ]
    )
    session.flush()
    existing_blocks = (
        {
            (b.claim_id, b.issue_id): b
            for b in session.scalars(
                select(KnowledgeBlock)
                .where(
                    KnowledgeBlock.vault_id == vault,
                    KnowledgeBlock.claim_id.in_(old_claim_versions.keys()),
                )
                .execution_options(populate_existing=True)
            )
        }
        if old_claim_versions
        else {}
    )
    # 승인 이력은 불변입니다. 내용 변경·누락·재차단 뒤 예전 hash로 돌아와도 자동 복구하지 않습니다.
    for (key, issue), block in existing_blocks.items():
        current = claims.get(key)
        if block.study_import_id and (
            not current
            or not current["active"]
            or current["claim_content_hash"] != old_claim_versions[key].content_hash
            or issue in current["blocking_issue_refs"]
        ):
            block.study_import_id = None
    for key, value in claims.items():
        session.add_all(
            [
                KnowledgeClaimSource(
                    import_id=import_id, vault_id=vault, claim_id=key, source_snapshot_id=source
                )
                for source in value["study"]["source_snapshot_ids"]
            ]
        )
        session.add_all(
            [
                KnowledgeBlock(
                    vault_id=vault, claim_id=key, issue_id=issue, first_seen_import_id=import_id
                )
                for issue in value["blocking_issue_refs"]
                if (key, issue) not in existing_blocks
            ]
        )
    session.flush()


def finish_import(
    session: Session, ticket: ImportTicket, validated: ValidatedExport
) -> ImportResult:
    """SAVEPOINT로 부분 저장을 막습니다. 인증과 commit은 호출자의 바깥 트랜잭션에 둡니다."""
    require_transaction(session)
    snapshot = validated.snapshot
    if (
        snapshot.manifest_id != ticket.manifest_id
        or validated.metadata.manifest_id != ticket.manifest_id
        or snapshot.vault_id != ticket.scope.vault_id
        or snapshot.scope_id != ticket.scope.scope_id
    ):
        raise KnowledgeImportError("EXPORT_INVALID")
    with session.begin_nested():
        session.scalar(
            select(KnowledgeVault)
            .where(KnowledgeVault.vault_id == ticket.scope.vault_id)
            .with_for_update()
        )
        row = _scope(session, ticket.scope.scope_key)
        if (
            row.lease_token != ticket.token
            or row.configuration_version != ticket.configuration_version
        ):
            raise KnowledgeImportError("IMPORT_REPLACED")
        if not row.enabled:
            raise KnowledgeImportError("SCOPE_DISABLED")
        if row.lease_expires_at <= _clock(session):
            raise KnowledgeImportError("IMPORT_REPLACED")
        known = session.scalar(
            select(KnowledgeImport).where(KnowledgeImport.manifest_id == ticket.manifest_id)
        )
        head = (
            session.get(KnowledgeImport, row.current_import_id) if row.current_import_id else None
        )
        if known is not None:
            if known.manifest_sha256 != validated.metadata.manifest_sha256:
                raise KnowledgeImportError("MANIFEST_CONFLICT")
            if known.id == row.current_import_id and not row.requires_new_revision:
                row.sync_state, row.last_error_code = "READY", None
            else:
                row.sync_state = row.lease_previous_state
                row.requires_new_revision = row.lease_previous_requires_new_revision
            if row.lease_expires_at <= _clock(session):
                raise KnowledgeImportError("IMPORT_REPLACED")
            _clear_lease(row)
            session.flush()
            return ImportResult(
                known.id,
                "NOOP",
                known.export_revision,
                head.id,
                head.export_revision,
                row.sync_state,
                {},
            )
        if (
            session.scalar(
                select(KnowledgeImport.id).where(
                    KnowledgeImport.scope_key == row.scope_key,
                    KnowledgeImport.export_revision == snapshot.export_revision,
                )
            )
            is not None
        ):
            raise KnowledgeImportError("REVISION_CONFLICT")
        if head is not None and snapshot.export_revision < head.export_revision:
            raise KnowledgeImportError("STALE_REVISION")
        concept_data = {item.concept_id: item.model_dump(mode="json") for item in snapshot.concepts}
        claim_data = {item.claim_id: item.model_dump(mode="json") for item in snapshot.claims}
        for value in concept_data.values():
            value["learning_objectives"].sort()
        for value in claim_data.values():
            value["study"]["source_snapshot_ids"].sort()
            value["blocking_issue_refs"].sort()
            value["verification"]["evidence"].sort(key=lambda evidence: evidence["evidence_id"])
        concepts = _identities(session, KnowledgeConcept, "concept_id", row, concept_data)
        claims = _identities(session, KnowledgeClaim, "claim_id", row, claim_data)
        for rows, data in ((concepts, concept_data), (claims, claim_data)):
            if any(
                key in rows and rows[key].owner_scope_key not in {None, row.scope_key}
                for key in data
            ):
                raise KnowledgeImportError("SCOPE_OWNERSHIP_CONFLICT")
        old_concepts = _versions(session, KnowledgeConceptVersion, "concept_id", concepts)
        old_claims = _versions(session, KnowledgeClaimVersion, "claim_id", claims)
        changed_claim_ids = tuple(
            key
            for key in claims
            if key not in claim_data
            or key not in old_claims
            or old_claims[key].data != claim_data[key]
        )
        changes = {
            "concepts": _changes(concepts, old_concepts, concept_data, row.scope_key),
            "claims": _changes(claims, old_claims, claim_data, row.scope_key),
        }
        for model, rows, data, id_name in (
            (KnowledgeConcept, concepts, concept_data, "concept_id"),
            (KnowledgeClaim, claims, claim_data, "claim_id"),
        ):
            for key in data:
                if key not in rows:
                    rows[key] = model(vault_id=row.vault_id, **{id_name: key}, active=False)
                    session.add(rows[key])
        session.flush()
        import_id = uuid4()
        session.add(
            KnowledgeImport(
                id=import_id,
                manifest_id=ticket.manifest_id,
                scope_key=row.scope_key,
                vault_id=row.vault_id,
                export_revision=snapshot.export_revision,
                manifest_sha256=validated.metadata.manifest_sha256,
                size_bytes=validated.metadata.size_bytes,
                schema_version=snapshot.schema_version,
                adapter_version=ADAPTER_VERSION,
                generated_at=snapshot.generated_at,
                changes=changes,
            )
        )
        session.flush()
        _save_history(session, ticket, validated, import_id, concept_data, claim_data, old_claims)
        for rows, data in ((concepts, concept_data), (claims, claim_data)):
            for key, identity in rows.items():
                if key in data:
                    identity.owner_scope_key, identity.current_import_id = row.scope_key, import_id
                    identity.active = data[key].get("active", True)
                elif identity.owner_scope_key == row.scope_key:
                    identity.owner_scope_key, identity.active = None, False
        lease_expires_at = row.lease_expires_at
        row.current_import_id, row.sync_state = import_id, "READY"
        row.requires_new_revision, row.last_error_code = False, None
        _clear_lease(row)
        session.flush()
        # 현재 게이트가 이 모듈의 오류 타입을 사용하므로 연동 경계에서 가져옵니다.
        from personal_learning_app.quiz_invalidation import invalidate_import_items

        invalidate_import_items(session, vault_id=row.vault_id, claim_ids=changed_claim_ids)
        if head is not None:
            # 최초 FULL 이전에는 승인 가능한 수정안이 없습니다.
            from personal_learning_app.corrections import confirm_synced

            confirm_synced(session, row)
        if lease_expires_at <= _clock(session):
            raise KnowledgeImportError("IMPORT_REPLACED")
        session.flush()
        return ImportResult(
            import_id,
            "APPLIED",
            snapshot.export_revision,
            import_id,
            snapshot.export_revision,
            row.sync_state,
            changes,
        )
