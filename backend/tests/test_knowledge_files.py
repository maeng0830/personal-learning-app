import os
import shutil
import socket
from pathlib import Path

import pytest
from knowledge_helpers import EXAMPLES, NOW, SCOPE
from pydantic import ValidationError

from personal_learning_app import knowledge_files
from personal_learning_app.knowledge import ExportScope, ExportValidationError
from personal_learning_app.knowledge_files import load_export


@pytest.fixture
def export_root(tmp_path):
    root = tmp_path / "exports"
    directory = root / SCOPE.relative_dir
    directory.mkdir(parents=True)
    for source in EXAMPLES.glob("*.json"):
        shutil.copyfile(source, directory / source.name)
    return root


def load(root, manifest_id="knowledge-r42", scope=SCOPE):
    return load_export(root, scope=scope, manifest_id=manifest_id, now=NOW)


def test_reads_registered_export_without_writing(export_root):
    directory = export_root / SCOPE.relative_dir
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    result = load(export_root)
    assert result.snapshot.vault_id == SCOPE.vault_id
    assert result.snapshot.claims[0].statement.startswith("데모 규칙")
    assert before == {path.name: path.read_bytes() for path in directory.iterdir()}
    assert not load(export_root, "knowledge-r43").snapshot.claims


@pytest.mark.parametrize(
    "relative",
    [
        "",
        "/tmp/private",
        "../private",
        "spring-tx/..",
        "spring-tx/../private",
        "spring-tx/./file",
        "spring-tx//file",
        "spring-tx/",
        "C:\\private",
        "spring\x00tx",
        "x" * 513,
        "\ud800",
    ],
)
def test_invalid_scope_paths_rejected(relative):
    with pytest.raises(ValidationError):
        ExportScope(**{**SCOPE.model_dump(), "relative_dir": relative})


@pytest.mark.parametrize(
    "manifest_id",
    [
        "../private",
        "/tmp/private",
        "knowledge-../private",
        "knowledge-",
        "knowledge-r42.json",
        "other-r42",
        "knowledge-r42\n",
        "knowledge-" + "r" * 96,
        None,
        1,
    ],
)
def test_invalid_manifest_id_never_opens_files(monkeypatch, manifest_id):
    def forbidden_open(*args, **kwargs):
        pytest.fail("Invalid ID reached file access")

    monkeypatch.setattr(knowledge_files.os, "open", forbidden_open)
    with pytest.raises(ExportValidationError, match="INVALID_INPUT"):
        load(Path("/unused"), manifest_id)


@pytest.mark.parametrize("suffix", ["json", "meta.json"])
def test_missing_and_incomplete_files(export_root, suffix):
    path = export_root / SCOPE.relative_dir / f"knowledge-r42.{suffix}"
    path.unlink()
    with pytest.raises(ExportValidationError, match="MANIFEST_NOT_FOUND") as error:
        load(export_root)
    assert str(export_root) not in str(error.value)
    path.write_bytes(b"{")
    with pytest.raises(ExportValidationError):
        load(export_root)


@pytest.mark.parametrize("suffix", ["json", "meta.json"])
@pytest.mark.parametrize("outside", [False, True])
def test_leaf_symlinks_inside_and_outside_root_rejected(export_root, tmp_path, suffix, outside):
    original = export_root / SCOPE.relative_dir / f"knowledge-r42.{suffix}"
    target = (tmp_path if outside else original.parent) / f"saved.{suffix}"
    original.rename(target)
    original.symlink_to(target)
    with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
        load(export_root)


@pytest.mark.parametrize("part", ["root", "root_parent", "scope"])
def test_symlink_directories_rejected(export_root, part):
    if part == "root":
        link = export_root.with_name("root-link")
        link.symlink_to(export_root, target_is_directory=True)
        root = link
    elif part == "root_parent":
        link = export_root.parent / "parent-link"
        link.symlink_to(export_root.parent, target_is_directory=True)
        root = link / export_root.name
    else:
        original = export_root / SCOPE.relative_dir
        target = export_root / "saved"
        original.rename(target)
        original.symlink_to(target, target_is_directory=True)
        root = export_root
    with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
        load(root)


@pytest.mark.parametrize("kind", ["directory", "fifo", "socket"])
@pytest.mark.parametrize("suffix", ["json", "meta.json"])
def test_non_regular_files_rejected_without_reading(export_root, kind, suffix, monkeypatch):
    path = export_root / SCOPE.relative_dir / f"knowledge-r42.{suffix}"
    path.unlink()
    server = None
    try:
        if kind == "directory":
            path.mkdir()
        elif kind == "fifo":
            os.mkfifo(path)
        else:
            server = socket.socket(socket.AF_UNIX)
            monkeypatch.chdir(path.parent)
            server.bind(path.name)
        with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
            load(export_root)
    finally:
        if server is not None:
            server.close()


@pytest.mark.parametrize(
    "suffix,limit",
    [
        ("json", knowledge_files.MAX_MANIFEST_BYTES),
        ("meta.json", knowledge_files.MAX_METADATA_BYTES),
    ],
)
def test_oversized_files_rejected(export_root, suffix, limit):
    path = export_root / SCOPE.relative_dir / f"knowledge-r42.{suffix}"
    with path.open("wb") as stream:
        stream.truncate(limit + 1)
    with pytest.raises(ExportValidationError, match="INPUT_TOO_LARGE"):
        load(export_root)


def test_short_reads_are_completed(export_root, monkeypatch):
    original_read = os.read

    def short_read(fd, amount):
        return original_read(fd, min(amount, 7))

    monkeypatch.setattr(knowledge_files.os, "read", short_read)
    assert load(export_root).snapshot.export_revision == 42


def test_file_growth_after_stat_still_has_a_bounded_read(export_root, monkeypatch):
    limit = 1024
    monkeypatch.setattr(knowledge_files, "MAX_MANIFEST_BYTES", limit)
    original_read = os.read
    bytes_read = 0
    grew = False

    def growing_read(fd, amount):
        nonlocal grew, bytes_read
        if os.readlink(f"/proc/self/fd/{fd}").endswith("knowledge-r43.json"):
            if not grew:
                path = export_root / SCOPE.relative_dir / "knowledge-r43.json"
                with path.open("ab") as stream:
                    stream.write(b" " * (limit + 1))
                grew = True
            chunk = original_read(fd, amount)
            bytes_read += len(chunk)
            return chunk
        return original_read(fd, amount)

    monkeypatch.setattr(knowledge_files.os, "read", growing_read)
    with pytest.raises(ExportValidationError, match="INPUT_TOO_LARGE"):
        load(export_root, "knowledge-r43")
    assert grew and bytes_read == limit + 1


def test_replacing_path_after_read_does_not_replace_validated_bytes(export_root, monkeypatch):
    original_read = knowledge_files._read_regular

    def replace_after_read(directory_fd, name, limit):
        raw = original_read(directory_fd, name, limit)
        if name == "knowledge-r42.json":
            path = export_root / SCOPE.relative_dir / name
            path.unlink()
            path.write_bytes(b"not the validated bytes")
        return raw

    monkeypatch.setattr(knowledge_files, "_read_regular", replace_after_read)
    assert load(export_root).snapshot.export_revision == 42


def test_replacing_parent_with_symlink_uses_pinned_directory(export_root, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "knowledge-r42.json").write_bytes(b"outside private content")
    original_open = os.open
    replaced = False

    def replace_parent(path, flags, *args, **kwargs):
        nonlocal replaced
        if path == "knowledge-r42.json" and not replaced:
            original = export_root / SCOPE.relative_dir
            original.rename(export_root / "saved")
            original.symlink_to(outside, target_is_directory=True)
            replaced = True
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(knowledge_files.os, "open", replace_parent)
    assert load(export_root).snapshot.export_revision == 42
    assert replaced


def test_permission_failure_is_sanitized(export_root):
    directory = export_root / SCOPE.relative_dir
    directory.chmod(0)
    try:
        with pytest.raises(ExportValidationError, match="IMPORT_UNAVAILABLE") as error:
            load(export_root)
        assert str(export_root) not in str(error.value)
        assert error.value.__suppress_context__
    finally:
        directory.chmod(0o700)


def test_failure_closes_all_descriptors(export_root):
    path = export_root / SCOPE.relative_dir / "knowledge-r42.json"
    path.unlink()
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(20):
        with pytest.raises(ExportValidationError):
            load(export_root)
    assert len(os.listdir("/proc/self/fd")) == before
