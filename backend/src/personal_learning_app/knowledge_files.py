"""등록된 export 폴더만 descriptor 기준으로 읽습니다. DB·네트워크 작업은 없습니다."""

import errno
import os
import stat
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path

from personal_learning_app.knowledge import (
    MAX_MANIFEST_BYTES,
    MAX_METADATA_BYTES,
    ExportScope,
    ExportValidationError,
    ValidatedExport,
    check_manifest_id,
    parse_export,
)


def _read_regular(directory_fd: int, name: str, limit: int) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ExportValidationError("EXPORT_INVALID")
        if info.st_size > limit:
            raise ExportValidationError("INPUT_TOO_LARGE")
        content = bytearray()
        while len(content) <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - len(content)))
            if not chunk:
                break
            content.extend(chunk)
        if len(content) > limit:
            raise ExportValidationError("INPUT_TOO_LARGE")
        return bytes(content)
    finally:
        os.close(fd)


@contextmanager
def _directory(root: Path, scope: ExportScope):
    try:
        root_parts = root.absolute().parts[1:]
        if ".." in root_parts:
            raise ExportValidationError("IMPORT_UNAVAILABLE")
        with ExitStack() as descriptors:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory_fd = os.open("/", flags)
            descriptors.callback(os.close, directory_fd)
            for part in (*root_parts, *scope.relative_dir.split("/")):
                directory_fd = os.open(part, flags, dir_fd=directory_fd)
                descriptors.callback(os.close, directory_fd)
            yield directory_fd
    except FileNotFoundError:
        raise ExportValidationError("MANIFEST_NOT_FOUND") from None
    except OSError as error:
        code = (
            "EXPORT_INVALID"
            if error.errno in {errno.ELOOP, errno.ENOTDIR, errno.ENXIO, errno.EISDIR}
            else "IMPORT_UNAVAILABLE"
        )
        raise ExportValidationError(code) from None


def latest_manifest_id(root: Path, scope: ExportScope) -> str | None:
    """발행 완료 표식이 가장 최근에 기록된 파일을 찾습니다. 내용은 별도로 검증합니다."""
    latest = None
    with _directory(root, scope) as directory_fd, os.scandir(directory_fd) as entries:
        for entry in entries:
            if not entry.name.endswith(".meta.json"):
                continue
            name = entry.name.removesuffix(".meta.json")
            try:
                check_manifest_id(name, scope)
            except ExportValidationError:
                continue
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                candidate = (info.st_mtime_ns, name)
                if latest is None or candidate > latest:
                    latest = candidate
    return latest[1] if latest else None


def read_manifest_files(root: Path, *, scope: ExportScope, manifest_id: str) -> tuple[bytes, bytes]:
    check_manifest_id(manifest_id, scope)
    with _directory(root, scope) as directory_fd:
        metadata_raw = _read_regular(directory_fd, f"{manifest_id}.meta.json", MAX_METADATA_BYTES)
        manifest_raw = _read_regular(directory_fd, f"{manifest_id}.json", MAX_MANIFEST_BYTES)
    return manifest_raw, metadata_raw


def load_export(
    root: Path, *, scope: ExportScope, manifest_id: str, now: datetime
) -> ValidatedExport:
    """파일을 한 번 읽고 검증한 결과만 반환합니다. 인증·DB 점유는 호출자 책임입니다."""
    manifest_raw, metadata_raw = read_manifest_files(root, scope=scope, manifest_id=manifest_id)
    return parse_export(manifest_raw, metadata_raw, scope=scope, manifest_id=manifest_id, now=now)
