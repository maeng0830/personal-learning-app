from datetime import datetime

from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    LargeBinary,
    SmallInteger,
    Text,
    delete,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

MIN_PASSWORD_LENGTH = 15
MAX_PASSWORD_LENGTH = 128
MAX_PASSWORD_BYTES = 1024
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


class PasswordValidationError(ValueError):
    pass


class AdminError(RuntimeError):
    pass


def validate_password(password: str) -> None:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise PasswordValidationError("비밀번호는 15~128자여야 합니다.")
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
