"""로컬 발급과 가져오기 인증을 관리합니다. 원문은 비공개 파일에만 저장합니다."""

import os
import re
import secrets
from datetime import UTC
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, SessionTransactionOrigin

from personal_learning_app.auth import AdminCredential, AuthError
from personal_learning_app.knowledge_models import (
    KnowledgeImportToken,
    KnowledgeImportTokenScope,
    KnowledgeScope,
)


class ImportTokenError(RuntimeError):
    pass


def issue_import_token(engine: Engine, scope_keys: list[str], output: Path) -> UUID:
    if (
        not scope_keys
        or len(set(scope_keys)) != len(scope_keys)
        or any(re.fullmatch(r"[a-z][a-z0-9_]{0,31}", key) is None for key in scope_keys)
    ):
        raise ImportTokenError("중복 없는 등록 scope 별칭을 지정해 주세요.")
    if not output.is_absolute():
        raise ImportTokenError("비밀 파일은 절대 경로로 지정해 주세요.")
    directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ImportTokenError(
                "출력 폴더는 실행 사용자 소유이며 그룹·다른 사용자 권한이 없어야 합니다."
            )
        with Session(engine) as session, session.begin():
            if session.scalar(select(AdminCredential.id).with_for_update(read=True)) is None:
                raise ImportTokenError("관리자를 먼저 설정해 주세요.")
            keys = list(
                session.scalars(
                    select(KnowledgeScope.scope_key)
                    .where(KnowledgeScope.scope_key.in_(scope_keys))
                    .order_by(KnowledgeScope.scope_key)
                    .with_for_update(read=True)
                )
            )
            if keys != sorted(scope_keys):
                raise ImportTokenError("등록된 scope만 지정할 수 있습니다.")
            identifier, secret = uuid4(), "pla_import_" + secrets.token_urlsafe(32)
            session.add(
                KnowledgeImportToken(id=identifier, token_hash=sha256(secret.encode()).digest())
            )
            session.flush()
            session.add_all(
                [KnowledgeImportTokenScope(token_id=identifier, scope_key=key) for key in keys]
            )
            session.flush()
            descriptor = os.open(
                output.name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=directory,
            )
            with os.fdopen(descriptor, "w", encoding="ascii") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(secret + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(directory)
        return identifier
    finally:
        # 실패한 파일도 경로로 삭제하지 않습니다. 다른 프로세스가 교체했을 수 있습니다.
        os.close(directory)


def revoke_import_token(engine: Engine, identifier: UUID) -> bool:
    with Session(engine) as session, session.begin():
        row = session.scalar(
            select(KnowledgeImportToken)
            .where(KnowledgeImportToken.id == identifier)
            .with_for_update()
        )
        if row is None:
            raise ImportTokenError("토큰 ID를 찾지 못했습니다.")
        if row.revoked_at is not None:
            return False
        row.revoked_at = session.scalar(select(func.clock_timestamp()))
        return True


def list_import_tokens(engine: Engine) -> list[dict]:
    with Session(engine) as session:
        rows = session.execute(
            select(KnowledgeImportToken, KnowledgeImportTokenScope.scope_key)
            .join(KnowledgeImportTokenScope)
            .order_by(
                KnowledgeImportToken.created_at,
                KnowledgeImportToken.id,
                KnowledgeImportTokenScope.scope_key,
            )
        )
        result = {}
        for row, scope_key in rows:
            item = result.setdefault(
                row.id,
                {
                    "token_id": str(row.id),
                    "created_at": row.created_at.astimezone(UTC).isoformat(),
                    "revoked_at": row.revoked_at.astimezone(UTC).isoformat()
                    if row.revoked_at
                    else None,
                    "scopes": [],
                },
            )
            item["scopes"].append(scope_key)
        return list(result.values())


def require_import_token(session: Session, token: str, scope_key: str) -> None:
    transaction = session.get_transaction()
    if transaction is None or transaction.origin != SessionTransactionOrigin.BEGIN:
        raise RuntimeError("Use an explicit Session.begin transaction")
    if re.fullmatch(r"pla_import_[A-Za-z0-9_-]{43}", token) is None:
        raise AuthError(401, "AUTH_REQUIRED", "유효한 import 토큰이 필요합니다.")
    admin = session.scalar(select(AdminCredential.id).with_for_update(read=True))
    row = session.scalar(
        select(KnowledgeImportToken)
        .where(KnowledgeImportToken.token_hash == sha256(token.encode()).digest())
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if admin is None or row is None or row.revoked_at is not None:
        raise AuthError(401, "AUTH_REQUIRED", "유효한 import 토큰이 필요합니다.")
    if session.get(KnowledgeImportTokenScope, (row.id, scope_key)) is None:
        raise AuthError(403, "SCOPE_FORBIDDEN", "허용된 scope만 가져올 수 있습니다.")
