import math
import re
import secrets
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    SmallInteger,
    Text,
    delete,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, SessionTransactionOrigin, mapped_column

MIN_PASSWORD_LENGTH = 11
MAX_PASSWORD_LENGTH = 128
MAX_PASSWORD_BYTES = 1024
SESSION_MAX_AGE = 604800
LOGIN_WINDOW = timedelta(minutes=5)
MAX_LOGIN_ATTEMPTS = 5
PASSWORD_HASH = PasswordHash((Argon2Hasher(time_cost=3, memory_cost=65536, parallelism=4),))


class Base(DeclarativeBase):
    pass


class AdminCredential(Base):
    __tablename__ = "admin_credentials"
    __table_args__ = (
        CheckConstraint("id = 1", name="admin_credentials_singleton"),
        CheckConstraint("credential_version > 0", name="admin_credentials_positive_version"),
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    password_hash: Mapped[str] = mapped_column(Text)
    credential_version: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    __table_args__ = (
        CheckConstraint("octet_length(token_hash) = 32", name="admin_sessions_token_length"),
        CheckConstraint("credential_version > 0", name="admin_sessions_positive_version"),
        CheckConstraint("expires_at > created_at", name="admin_sessions_expiry"),
    )

    token_hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    admin_id: Mapped[int] = mapped_column(SmallInteger, ForeignKey("admin_credentials.id"))
    credential_version: Mapped[int] = mapped_column(BigInteger)
    csrf_token: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class LoginLimit(Base):
    __tablename__ = "auth_login_limits"
    __table_args__ = (
        CheckConstraint("id = 1", name="auth_login_limits_singleton"),
        CheckConstraint("attempt_count BETWEEN 0 AND 5", name="auth_login_limits_attempts"),
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(Integer)


class PasswordValidationError(ValueError):
    pass


class AdminError(RuntimeError):
    pass


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


def validate_password(password: str) -> None:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise PasswordValidationError("비밀번호는 11~128자여야 합니다.")
    try:
        encoded = password.encode("utf-8")
    except UnicodeEncodeError:
        raise PasswordValidationError("올바른 UTF-8 비밀번호를 입력해 주세요.") from None
    if len(encoded) > MAX_PASSWORD_BYTES:
        raise PasswordValidationError("비밀번호는 UTF-8 기준 1024 bytes 이하여야 합니다.")


def initialize_admin(engine: Engine, password: str) -> None:
    validate_password(password)
    password_hash = PASSWORD_HASH.hash(password)
    with Session(engine) as session, session.begin():
        inserted = session.scalar(
            insert(AdminCredential)
            .values(id=1, password_hash=password_hash, credential_version=1)
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(AdminCredential.id)
        )
        if inserted is None:
            raise AdminError("관리자가 이미 설정되어 있습니다. reset-password를 사용해 주세요.")


def reset_password(engine: Engine, password: str) -> None:
    validate_password(password)
    password_hash = PASSWORD_HASH.hash(password)
    with Session(engine) as session, session.begin():
        credential = session.scalar(
            select(AdminCredential).where(AdminCredential.id == 1).with_for_update()
        )
        if credential is None:
            raise AdminError("관리자가 없습니다. 먼저 init을 실행해 주세요.")
        credential.password_hash = password_hash
        credential.credential_version += 1
        credential.updated_at = func.now()
        session.execute(delete(AdminSession))


def _token_hash(token: str | None) -> bytes | None:
    if token is None or re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None:
        return None
    return sha256(token.encode("ascii")).digest()


def _session_payload(row: AdminSession) -> dict:
    return {
        "authenticated": True,
        "admin_configured": True,
        "csrf_token": row.csrf_token,
        "expires_at": row.expires_at.astimezone(UTC).isoformat(),
    }


def session_status(engine: Engine, token: str | None) -> dict:
    with Session(engine) as session:
        configured = session.scalar(select(AdminCredential.id)) is not None
        digest = _token_hash(token)
        if configured and digest is not None:
            row = session.scalar(
                select(AdminSession)
                .join(AdminCredential)
                .where(
                    AdminSession.token_hash == digest,
                    AdminSession.credential_version == AdminCredential.credential_version,
                    AdminSession.expires_at > func.clock_timestamp(),
                )
            )
            if row is not None:
                return _session_payload(row)
        return {"authenticated": False, "admin_configured": configured}


def reserve_login_attempt(engine: Engine) -> None:
    with Session(engine) as session, session.begin():
        session.execute(
            insert(LoginLimit)
            .values(id=1, window_started_at=func.clock_timestamp(), attempt_count=0)
            .on_conflict_do_nothing(index_elements=["id"])
        )
        limit = session.scalar(select(LoginLimit).where(LoginLimit.id == 1).with_for_update())
        now = session.scalar(select(func.clock_timestamp()))
        if now >= limit.window_started_at + LOGIN_WINDOW:
            limit.window_started_at = now
            limit.attempt_count = 0
        if limit.attempt_count >= MAX_LOGIN_ATTEMPTS:
            remaining = math.ceil((limit.window_started_at + LOGIN_WINDOW - now).total_seconds())
            raise AuthError(
                429, "LOGIN_RATE_LIMITED", "잠시 후 다시 로그인해 주세요.", max(1, remaining)
            )
        limit.attempt_count += 1


def login(engine: Engine, password: str, current_token: str | None) -> tuple[str, dict]:
    validate_password(password)
    reserve_login_attempt(engine)
    with Session(engine) as session:
        snapshot = session.execute(
            select(AdminCredential.password_hash, AdminCredential.credential_version).where(
                AdminCredential.id == 1
            )
        ).one_or_none()
    if snapshot is None:
        raise AuthError(503, "ADMIN_NOT_CONFIGURED", "로컬 터미널에서 관리자를 먼저 설정해 주세요.")
    # 해시 검증 중에는 DB 트랜잭션이나 관리자 잠금을 유지하지 않습니다.
    if not PASSWORD_HASH.verify(password, snapshot.password_hash):
        raise AuthError(401, "INVALID_CREDENTIALS", "비밀번호를 확인해 주세요.")
    with Session(engine) as session, session.begin():
        credential = session.scalar(
            select(AdminCredential).where(AdminCredential.id == 1).with_for_update(read=True)
        )
        if credential is None or credential.credential_version != snapshot.credential_version:
            raise AuthError(401, "INVALID_CREDENTIALS", "비밀번호를 확인해 주세요.")
        digest = _token_hash(current_token)
        if digest is not None:
            previous = session.scalar(
                select(AdminSession).where(AdminSession.token_hash == digest).with_for_update()
            )
            if previous is not None:
                session.delete(previous)
        now = session.scalar(select(func.clock_timestamp()))
        # 다른 로그인·로그아웃이 잠근 세션은 건너뛰어 잠금 순환을 방지합니다.
        expired = session.scalars(
            select(AdminSession)
            .where(AdminSession.expires_at <= now)
            .with_for_update(skip_locked=True)
        ).all()
        for row in expired:
            session.delete(row)
        token = secrets.token_urlsafe(32)
        row = AdminSession(
            token_hash=sha256(token.encode("ascii")).digest(),
            admin_id=1,
            credential_version=credential.credential_version,
            csrf_token=secrets.token_urlsafe(32),
            created_at=now,
            expires_at=now + timedelta(seconds=SESSION_MAX_AGE),
        )
        session.add(row)
        payload = _session_payload(row)
    return token, payload


def require_admin_session(
    session: Session, token: str | None, *, exclusive: bool = False
) -> AdminSession:
    """호출자의 트랜잭션에서 관리자 → 세션 잠금을 유지하며 인증을 재검사합니다."""
    transaction = session.get_transaction()
    if transaction is None or transaction.origin != SessionTransactionOrigin.BEGIN:
        raise RuntimeError("Use an explicit Session.begin transaction")
    credential = session.scalar(
        select(AdminCredential)
        .where(AdminCredential.id == 1)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    digest = _token_hash(token)
    row = (
        None
        if digest is None
        else session.scalar(
            select(AdminSession)
            .where(AdminSession.token_hash == digest)
            .with_for_update(read=not exclusive)
            .execution_options(populate_existing=True)
        )
    )
    with session.no_autoflush:
        now = session.scalar(select(func.clock_timestamp()))
    if (
        credential is None
        or row is None
        or row.credential_version != credential.credential_version
        or row.expires_at <= now
    ):
        raise AuthError(401, "UNAUTHENTICATED", "다시 로그인해 주세요.")
    return row


def require_csrf(row: AdminSession, csrf_token: str | None) -> None:
    if csrf_token is None or not secrets.compare_digest(
        row.csrf_token.encode("utf-8"), csrf_token.encode("utf-8")
    ):
        raise AuthError(403, "CSRF_REJECTED", "요청을 확인하지 못했습니다. 새로고침해 주세요.")


def logout(engine: Engine, token: str | None, csrf_token: str | None) -> None:
    with Session(engine) as session, session.begin():
        row = require_admin_session(session, token, exclusive=True)
        require_csrf(row, csrf_token)
        session.delete(row)
