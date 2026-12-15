"""Direct unit tests for BlueprintFileStore atomic transactions and backup rotation."""

import asyncio
import errno
import os
import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.blueprints_updater.exceptions import (
    FileClaimRollbackIncompleteError,
    FileDeletionSyncError,
    FileReplacementVerificationError,
    FileRevisionMismatchError,
)
from custom_components.blueprints_updater.file_store import (
    BlueprintFileStore,
    FileRevisionPrecondition,
    _fsync_dir,
    _sync_required_directory,
)


@pytest.mark.asyncio
async def test_file_store_atomic_install_and_rotate_backups(tmp_path: Path) -> None:
    """Test installing content atomically and rotating backups up to max_backups."""
    target_file = tmp_path / "test_blueprint.yaml"
    file_path = str(target_file)

    initial_content = "blueprint:\n  name: Version 1\n"
    res1 = BlueprintFileStore.install(
        file_path=file_path,
        content=initial_content,
        max_backups=2,
        create_backup=False,
        precondition=FileRevisionPrecondition.missing(),
    )
    assert target_file.read_text(encoding="utf-8") == initial_content
    assert res1.backups_count == 0

    precondition1 = BlueprintFileStore.capture_precondition(file_path)
    assert precondition1.must_exist is True
    assert precondition1.content_hash == res1.content_hash

    v2_content = "blueprint:\n  name: Version 2\n"
    res2 = BlueprintFileStore.install(
        file_path=file_path,
        content=v2_content,
        max_backups=2,
        create_backup=True,
        precondition=precondition1,
    )
    assert target_file.read_text(encoding="utf-8") == v2_content
    assert res2.backups_count == 1
    assert BlueprintFileStore.read_backup(file_path, 1) == initial_content

    precondition2 = BlueprintFileStore.capture_precondition(file_path)

    v3_content = "blueprint:\n  name: Version 3\n"
    res3 = BlueprintFileStore.install(
        file_path=file_path,
        content=v3_content,
        max_backups=2,
        create_backup=True,
        precondition=precondition2,
    )
    assert target_file.read_text(encoding="utf-8") == v3_content
    assert res3.backups_count == 2
    assert BlueprintFileStore.read_backup(file_path, 1) == v2_content
    assert BlueprintFileStore.read_backup(file_path, 2) == initial_content


def test_reviewed_install_retry_preserves_rollback(tmp_path: Path, monkeypatch) -> None:
    """Retrying a committed fork with retention one keeps the pre-switch revision."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"original")
    path = str(target)
    original = BlueprintFileStore.capture_precondition(path)
    BlueprintFileStore.install(path, b"original", 1, True, original)
    assert (tmp_path / "bp.yaml.bak.1").read_bytes() == b"original"
    original = BlueprintFileStore.capture_precondition(path)
    BlueprintFileStore.install(path, b"fork", 1, True, original)
    reviewed = BlueprintFileStore.capture_precondition(path)
    real_open = os.open

    def deny_backup(path, flags, *args, **kwargs):
        """Preserving the rollback slot must not require reading it."""
        if path == str(target) + ".bak.1":
            raise PermissionError
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_backup)
    result = BlueprintFileStore.install(path, b"fork", 1, True, reviewed)
    assert result.content_hash == reviewed.content_hash
    assert result.backups_count == 1
    assert target.read_bytes() == b"fork"
    target.write_bytes(b"edited")
    with pytest.raises(FileRevisionMismatchError):
        BlueprintFileStore.install(path, b"fork", 1, True, reviewed)
    assert target.read_bytes() == b"edited"
    assert (tmp_path / "bp.yaml.bak.1").read_bytes() == b"original"


@pytest.mark.asyncio
async def test_file_store_precondition_mismatch_raises(tmp_path: Path) -> None:
    """Test that a stale content hash precondition raises FileRevisionMismatchError."""
    target_file = tmp_path / "mismatch_blueprint.yaml"
    file_path = str(target_file)

    target_file.write_text("blueprint:\n  name: Original\n", encoding="utf-8")

    stale_precondition = FileRevisionPrecondition.existing("0" * 64)

    with pytest.raises(FileRevisionMismatchError, match="content changed"):
        BlueprintFileStore.install(
            file_path=file_path,
            content="blueprint:\n  name: New\n",
            max_backups=3,
            create_backup=True,
            precondition=stale_precondition,
        )


@pytest.mark.asyncio
async def test_file_store_restore_prevalidated_content(tmp_path: Path) -> None:
    """Test restoring prevalidated content while preserving current file as backup."""
    target_file = tmp_path / "restore_target.yaml"
    file_path = str(target_file)

    target_file.write_text("blueprint:\n  name: Current Corrupted\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(file_path)

    good_content = "blueprint:\n  name: Known Good\n"
    res = BlueprintFileStore.install(
        file_path,
        good_content,
        3,
        create_backup=True,
        precondition=precondition,
        restoring=True,
    )

    assert target_file.read_text(encoding="utf-8") == good_content
    assert res.backups_count == 1
    assert "Corrupted" in BlueprintFileStore.read_backup(file_path, 1)
    assert not list(tmp_path.glob(f".{target_file.name}.*"))


@pytest.mark.asyncio
async def test_file_store_path_transaction_lock(tmp_path: Path) -> None:
    """Test serializing path mutations through path locks with concurrent tasks."""
    target_file = tmp_path / "lock_test.yaml"
    file_path = str(target_file)

    task1_entered = asyncio.Event()
    task1_release = asyncio.Event()
    task2_entered = asyncio.Event()

    async def _task1() -> None:
        """Acquire transaction lock and signal entry."""
        async with BlueprintFileStore.transaction(file_path):
            target_file.write_text("blueprint:\n  name: Task 1\n", encoding="utf-8")
            task1_entered.set()
            await task1_release.wait()

    async def _task2() -> None:
        """Acquire transaction lock after task1 releases."""
        async with BlueprintFileStore.transaction(file_path):
            task2_entered.set()
            target_file.write_text("blueprint:\n  name: Task 2\n", encoding="utf-8")

    t1 = asyncio.create_task(_task1())
    await task1_entered.wait()

    t2 = asyncio.create_task(_task2())
    await asyncio.sleep(0.01)

    assert not task2_entered.is_set()
    assert target_file.read_text(encoding="utf-8") == "blueprint:\n  name: Task 1\n"
    assert os.path.exists(file_path)

    task1_release.set()
    await asyncio.gather(t1, t2)

    assert task2_entered.is_set()
    assert target_file.read_text(encoding="utf-8") == "blueprint:\n  name: Task 2\n"


def test_restore_claimed_file_preserves_claim_when_link_fails(tmp_path: Path, monkeypatch) -> None:
    """A failed hard-link restore preserves the claim instead of replacing."""
    claim = tmp_path / "claimed.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    target = tmp_path / "test.yaml"

    def failing_link(source, destination):
        """Simulate filesystems without hard-link support."""
        raise OSError("Operation not permitted")

    monkeypatch.setattr(os, "link", failing_link)
    BlueprintFileStore._restore_claimed_file(str(claim), str(target))
    assert claim.read_text(encoding="utf-8") == "claimed\n"
    assert not target.exists()


def test_remove_restores_claim_when_unlink_fails(tmp_path: Path, monkeypatch) -> None:
    """If unlinking the claim fails, the reviewed file is restored and kept."""
    target = tmp_path / "test.yaml"
    target.write_text("reviewed\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_remove = os.remove
    claim_removals = 0

    def failing_claim_remove(path, *args, **kwargs):
        """Fail only the post-verify removal of the claimed .delete sibling."""
        nonlocal claim_removals
        if str(path).endswith(".delete"):
            claim_removals += 1
            if claim_removals == 1:
                raise OSError("cannot unlink claim")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(os, "remove", failing_claim_remove)
    assert BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition) is False
    assert target.read_text(encoding="utf-8") == "reviewed\n"


def test_capture_precondition_rejects_directory(tmp_path: Path) -> None:
    """Capturing a precondition for a directory raises a revision mismatch."""
    with pytest.raises(FileRevisionMismatchError, match="not a regular file"):
        BlueprintFileStore.capture_precondition(str(tmp_path))


def test_fsync_dir_failure_propagates_io_errors(tmp_path: Path, monkeypatch) -> None:
    """Genuine directory fsync failures propagate; unsupported ones do not."""

    def failing_open(*_args, **_kwargs):
        """Simulate a genuine I/O failure opening the directory."""
        raise OSError(errno.EIO, "io error")

    monkeypatch.setattr(os, "open", failing_open)
    with pytest.raises(OSError, match="io error"):
        _fsync_dir(str(tmp_path))

    def unsupported_open(*_args, **_kwargs):
        """Simulate an unsupported-platform directory open."""
        raise OSError(errno.EINVAL, "unsupported")

    monkeypatch.setattr(os, "open", unsupported_open)
    _fsync_dir(str(tmp_path))  # unsupported: swallowed by design
    with pytest.raises(OSError, match="support for directory fsync"):
        _sync_required_directory(str(tmp_path))


def test_restore_claimed_file_links_back_when_absent(tmp_path: Path) -> None:
    """A claimed file links back to its path and the claim is removed."""
    claim = tmp_path / "claimed.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    target = tmp_path / "test.yaml"
    BlueprintFileStore._restore_claimed_file(str(claim), str(target))
    assert target.read_text(encoding="utf-8") == "claimed\n"
    assert not claim.exists()


def test_remove_without_precondition_failure_returns_false(tmp_path: Path, monkeypatch) -> None:
    """Legacy no-precondition removal failure reports False and keeps backups."""
    target = tmp_path / "test.yaml"
    target.write_text("content\n", encoding="utf-8")
    (tmp_path / "test.yaml.bak.1").write_text("backup\n", encoding="utf-8")
    real_remove = os.remove

    def failing_remove(path, *args, **kwargs):
        """Fail removal of the blueprint file itself."""
        if str(path) == str(target):
            raise OSError("cannot remove")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(os, "remove", failing_remove)
    assert BlueprintFileStore.remove_blueprint_and_backups(str(target)) is False
    assert (tmp_path / "test.yaml.bak.1").exists()


def test_remove_backup_scan_failure_and_backup_remove_failure(tmp_path: Path, monkeypatch) -> None:
    """Backup scan/removal failures return False with the backup retained."""
    target = tmp_path / "test.yaml"
    target.write_text("content\n", encoding="utf-8")
    backup = tmp_path / "test.yaml.bak.1"
    backup.write_text("backup\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))

    def failing_find(*_args, **_kwargs):
        """Simulate a directory scan failure."""
        raise OSError("scan failed")

    monkeypatch.setattr(BlueprintFileStore, "_find_backup_files", staticmethod(failing_find))
    assert BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition) is False
    assert not target.exists()
    assert backup.exists()

    target.write_text("content2\n", encoding="utf-8")
    precondition2 = BlueprintFileStore.capture_precondition(str(target))
    monkeypatch.undo()
    real_remove = os.remove

    def failing_backup_remove(path, *args, **kwargs):
        """Fail removal of backup files only."""
        if str(path).endswith(".bak.1"):
            raise OSError("cannot remove backup")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(os, "remove", failing_backup_remove)
    assert BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition2) is False
    assert backup.exists()


def test_restore_claimed_file_preserves_both_when_dest_occupied(tmp_path: Path) -> None:
    """An occupied destination is never overwritten by claim restoration."""
    claim = tmp_path / "claimed.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    target = tmp_path / "test.yaml"
    target.write_text("occupant\n", encoding="utf-8")
    BlueprintFileStore._restore_claimed_file(str(claim), str(target))
    assert claim.read_text(encoding="utf-8") == "claimed\n"
    assert target.read_text(encoding="utf-8") == "occupant\n"


def test_remove_claim_vanish_proceeds_to_backup_cleanup(tmp_path: Path, monkeypatch) -> None:
    """A file vanishing during the claim rename still completes cleanup."""
    target = tmp_path / "test.yaml"
    target.write_text("reviewed\n", encoding="utf-8")
    backup = tmp_path / "test.yaml.bak.1"
    backup.write_text("backup\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_replace = os.replace
    vanished = False

    def replace_then_vanish(source: str, destination: str) -> None:
        """Delete the target and raise FileNotFoundError on the claim rename."""
        nonlocal vanished
        if not vanished and destination.endswith(".delete"):
            vanished = True
            target.unlink()
            raise FileNotFoundError(source)
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace_then_vanish)
    assert BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition) is True
    assert not target.exists()
    assert not backup.exists()


def test_precondition_rejects_contradictory_construction() -> None:
    """Contradictory precondition fields raise ValueError at construction."""
    with pytest.raises(ValueError, match="requires a content hash"):
        FileRevisionPrecondition(must_exist=True)
    with pytest.raises(ValueError, match="cannot include a content hash"):
        FileRevisionPrecondition(must_exist=False, content_hash="abc")


def test_hash_file_if_regular_missing_and_directory(tmp_path: Path) -> None:
    """Missing and non-regular paths hash to None."""
    assert BlueprintFileStore.hash_file_if_regular(str(tmp_path / "nope.yaml")) is None
    assert BlueprintFileStore.hash_file_if_regular(str(tmp_path)) is None


def test_remove_requires_reviewed_hash(tmp_path: Path) -> None:
    """A changed file is not deleted and its backups survive."""
    target = tmp_path / "test.yaml"
    target.write_text("reviewed\n", encoding="utf-8")
    (tmp_path / "test.yaml.bak.1").write_text("backup\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    target.write_text("replaced\n", encoding="utf-8")
    with pytest.raises(FileRevisionMismatchError, match="content changed"):
        BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition)
    assert target.read_text(encoding="utf-8") == "replaced\n"
    assert (tmp_path / "test.yaml.bak.1").exists()


def test_remove_claim_restores_replacement_changed_after_review(
    tmp_path: Path, monkeypatch
) -> None:
    """A replacement swapped in before the claim is restored, not deleted."""
    target = tmp_path / "test.yaml"
    target.write_text("reviewed\n", encoding="utf-8")
    (tmp_path / "test.yaml.bak.1").write_text("backup\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_replace = os.replace
    swapped = False

    def replace_with_swap(source: str, destination: str) -> None:
        """Swap in replacement content before the first claim rename."""
        nonlocal swapped
        if not swapped and destination.endswith(".delete"):
            swapped = True
            target.write_text("replacement\n", encoding="utf-8")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace_with_swap)
    with pytest.raises(FileRevisionMismatchError, match="content changed"):
        BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition)
    assert target.read_text(encoding="utf-8") == "replacement\n"
    assert (tmp_path / "test.yaml.bak.1").exists()


def test_remove_keeps_backups_when_target_reappears(tmp_path: Path, monkeypatch) -> None:
    """Backups are preserved when the blueprint reappears during cleanup."""
    target = tmp_path / "test.yaml"
    target.write_text("reviewed\n", encoding="utf-8")
    (tmp_path / "test.yaml.bak.1").write_text("backup\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    original_find = BlueprintFileStore._find_backup_files

    def find_and_recreate(file_path: str, min_version: int = 1, **_kwargs):
        """Recreate the target right after the backup scan."""
        found = original_find(file_path, min_version)
        target.write_text("recreated\n", encoding="utf-8")
        return found

    monkeypatch.setattr(BlueprintFileStore, "_find_backup_files", staticmethod(find_and_recreate))
    assert BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition) is False
    assert target.read_text(encoding="utf-8") == "recreated\n"
    assert (tmp_path / "test.yaml.bak.1").exists()


def test_post_commit_verification_failure_is_distinct(tmp_path: Path, monkeypatch) -> None:
    """Post-commit hash failure raises the committed-unverified sibling type."""
    target = tmp_path / "test.yaml"
    target.write_text("old\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    original_hash = BlueprintFileStore.hash_file_if_regular

    def corrupt_after_commit(file_path: str):
        """Report a wrong digest only for the active target's final check.

        The final check is identified by state, not call count: the new
        content is live and the retirement claim is already gone.
        """
        if (
            str(file_path) == str(target)
            and target.exists()
            and target.read_text(encoding="utf-8") == "new\n"
            and not list(tmp_path.glob("*.delete"))
        ):
            return "0" * 64
        return original_hash(file_path)

    monkeypatch.setattr(
        BlueprintFileStore, "hash_file_if_regular", staticmethod(corrupt_after_commit)
    )
    with pytest.raises(FileReplacementVerificationError):
        BlueprintFileStore.install(
            str(target),
            "new\n",
            max_backups=3,
            create_backup=True,
            precondition=precondition,
        )
    assert target.read_text(encoding="utf-8") == "new\n"
    assert not issubclass(FileReplacementVerificationError, FileRevisionMismatchError)
    # The failure surfaced at the final check, after claim retirement.
    assert not list(tmp_path.glob("*.delete"))


def test_install_crlf_content_exact_bytes(tmp_path: Path) -> None:
    """CRLF and mixed-ending content verify by exact bytes."""
    target = tmp_path / "bp.yaml"
    result = BlueprintFileStore.install(str(target), "a: 1\r\nb: 2\n", 3, False)
    assert target.read_bytes() == b"a: 1\r\nb: 2\n"
    assert result.content_hash == BlueprintFileStore._hash_file(str(target))


def test_install_claim_cas_preserves_concurrent_editor_revision(
    tmp_path: Path, monkeypatch
) -> None:
    """An editor revision landing during commit is never overwritten."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev-A\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_replace = os.replace
    renamed = {"done": False}

    def racing_replace(source, destination):
        """Recreate the target right after the claim rename."""
        result = real_replace(source, destination)
        if str(destination).endswith(".delete") and not renamed["done"]:
            renamed["done"] = True
            target.write_text("rev-editor\n", encoding="utf-8")
        return result

    monkeypatch.setattr(os, "replace", racing_replace)
    with pytest.raises(FileRevisionMismatchError):
        BlueprintFileStore.install(str(target), "rev-C\n", 0, False, precondition=precondition)
    assert target.read_text(encoding="utf-8") == "rev-editor\n"


def test_install_post_commit_fsync_failure_is_committed_error(tmp_path: Path, monkeypatch) -> None:
    """A genuine directory-sync failure after commit requires recovery."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev-A\n", encoding="utf-8")

    leaf_syncs = {"count": 0}

    def failing_fsync_dir(directory):
        """Fail only the post-commit sync of the target directory."""
        if str(directory) == str(tmp_path):
            leaf_syncs["count"] += 1
            if leaf_syncs["count"] >= 1:
                raise OSError(errno.EIO, "io error")

    monkeypatch.setattr(
        "custom_components.blueprints_updater.file_store._fsync_dir", failing_fsync_dir
    )
    with pytest.raises(FileReplacementVerificationError) as exc_info:
        BlueprintFileStore.install(str(target), "rev-B\n", 0, False)
    assert exc_info.value.committed is True
    assert target.read_text(encoding="utf-8") == "rev-B\n"


def test_recover_orphaned_claim_restores_missing_target(tmp_path: Path) -> None:
    """A claim left by a crashed mutation links back when the target is absent."""
    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    BlueprintFileStore._recover_orphaned_claims(str(target))
    assert target.read_text(encoding="utf-8") == "claimed\n"
    assert not claim.exists()


def test_recover_orphaned_claim_never_overwrites_newer_target(tmp_path: Path) -> None:
    """An occupied target always wins over an orphaned claim."""
    target = tmp_path / "bp.yaml"
    target.write_text("newer\n", encoding="utf-8")
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    BlueprintFileStore._recover_orphaned_claims(str(target))
    assert target.read_text(encoding="utf-8") == "newer\n"
    assert not claim.exists()
    superseded = tmp_path / ".bp.yaml.deadbeef.delete.superseded"
    assert superseded.read_text(encoding="utf-8") == "claimed\n"


def test_unconditional_install_rejects_fifo(tmp_path: Path) -> None:
    """A missing precondition does not authorize replacing a special file."""
    target = tmp_path / "bp.yaml"
    os.mkfifo(target)
    with pytest.raises(FileRevisionMismatchError):
        BlueprintFileStore.install(str(target), "new", 0, False)
    assert target.is_fifo()


def test_commit_confirmation_requires_synced_parent(tmp_path: Path, monkeypatch) -> None:
    """A transiently missing parent cannot confirm a matching file."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"current")
    digest = BlueprintFileStore._hash_file(str(target))
    replacement = tmp_path / "replacement"
    replacement.write_bytes(target.read_bytes())
    replacement.replace(target)
    synced: list[os.stat_result] = []
    real_fsync = os.fsync

    def track_sync(descriptor: int) -> None:
        """Record the inode synced for each durability check."""
        synced.append(os.fstat(descriptor))
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", track_sync)
    assert BlueprintFileStore.confirm_file_commit(str(target), digest)
    assert os.path.samestat(synced[0], target.stat())
    assert os.path.samestat(synced[1], tmp_path.stat())
    real_open = os.open

    def missing_parent(path, *args, **kwargs):
        """Simulate a directory temporarily absent at sync time."""
        if path == str(tmp_path):
            raise FileNotFoundError(errno.ENOENT, "directory missing")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", missing_parent)
    assert not BlueprintFileStore.confirm_file_commit(str(target), digest)


@pytest.mark.parametrize("replacement", ["rev-editor\n", "rev-B\n"])
def test_install_active_replacement_before_retirement_preserves_claim(
    tmp_path: Path, monkeypatch, replacement: str
) -> None:
    """An active replacement before retirement keeps the old claim intact."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev-A\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_link = os.link

    def racing_link(source, destination):
        """Replace the active file right after the install link lands."""
        result = real_link(source, destination)
        if str(destination) == str(target):
            editor = tmp_path / "editor"
            editor.write_text(replacement, encoding="utf-8")
            os.replace(editor, target)
        return result

    monkeypatch.setattr(os, "link", racing_link)
    with pytest.raises(FileReplacementVerificationError):
        BlueprintFileStore.install(str(target), "rev-B\n", 0, False, precondition=precondition)
    assert target.read_text(encoding="utf-8") == replacement
    claims = list(tmp_path.glob("*.delete"))
    assert len(claims) == 1
    assert claims[0].read_text(encoding="utf-8") == "rev-A\n"


def test_recover_same_inode_claim_syncs_before_superseding(tmp_path: Path, monkeypatch) -> None:
    """A same-inode claim is only retired after the directory sync succeeds."""
    target = tmp_path / "bp.yaml"
    target.write_text("content\n", encoding="utf-8")
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    os.link(target, claim)
    sync_calls = {"count": 0}

    def flaky_fsync_dir(directory):
        """Fail the first sync, then delegate to the real directory sync."""
        sync_calls["count"] += 1
        if sync_calls["count"] == 1:
            raise OSError("sync unavailable")
        return _fsync_dir(directory)

    monkeypatch.setattr(
        "custom_components.blueprints_updater.file_store._fsync_dir", flaky_fsync_dir
    )
    BlueprintFileStore._recover_orphaned_claims(str(target))
    # Sync failed: the claim stays recoverable instead of being retired.
    assert claim.exists()
    BlueprintFileStore._recover_orphaned_claims(str(target))
    assert not claim.exists()
    assert (tmp_path / ".bp.yaml.deadbeef.delete.superseded").exists()
    assert target.read_text(encoding="utf-8") == "content\n"


def test_recover_different_inode_claim_syncs_before_superseding(
    tmp_path: Path, monkeypatch
) -> None:
    """Interrupted install: a failed sync retains the claim, a retry supersedes it."""
    target = tmp_path / "bp.yaml"
    target.write_text("newer\n", encoding="utf-8")
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    sync_calls = {"count": 0}

    def flaky_fsync_dir(directory):
        """Fail the first sync, then delegate to the real directory sync."""
        sync_calls["count"] += 1
        if sync_calls["count"] == 1:
            raise OSError("sync unavailable")
        return _fsync_dir(directory)

    monkeypatch.setattr(
        "custom_components.blueprints_updater.file_store._fsync_dir", flaky_fsync_dir
    )
    BlueprintFileStore._recover_orphaned_claims(str(target))
    # Sync failed: claim retained recoverable, active replacement intact.
    assert claim.exists()
    assert target.read_text(encoding="utf-8") == "newer\n"
    BlueprintFileStore._recover_orphaned_claims(str(target))
    assert not claim.exists()
    assert (tmp_path / ".bp.yaml.deadbeef.delete.superseded").exists()
    assert target.read_text(encoding="utf-8") == "newer\n"


def test_recover_claim_keeps_claim_when_active_not_regular(tmp_path: Path) -> None:
    """A non-regular active path never supersedes the only claimed copy."""
    target = tmp_path / "bp.yaml"
    target.mkdir()
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")

    BlueprintFileStore._recover_orphaned_claims(str(target))

    assert claim.exists()
    assert target.is_dir()


def test_link_claim_into_place_reports_unlink_failure(tmp_path: Path, monkeypatch) -> None:
    """A failed claim unlink keeps the restored link and reports incomplete."""
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    target = tmp_path / "bp.yaml"
    real_remove = os.remove

    def failing_remove(path):
        """Fail only the claim retirement unlink."""
        if str(path) == str(claim):
            raise OSError("unlink unavailable")
        return real_remove(path)

    monkeypatch.setattr(os, "remove", failing_remove)
    assert BlueprintFileStore._link_claim_into_place(str(claim), str(target)) is False
    assert target.read_text(encoding="utf-8") == "claimed\n"
    assert claim.exists()


def test_bare_filename_backup_scan_uses_current_directory(tmp_path: Path, monkeypatch) -> None:
    """A bare blueprint name finds backups in the working directory."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bp.yaml").write_text("content\n", encoding="utf-8")
    (tmp_path / "bp.yaml.bak.1").write_text("backup\n", encoding="utf-8")

    found = BlueprintFileStore._find_backup_files("bp.yaml")
    assert [version for version, _path in found] == [1]
    assert BlueprintFileStore.remove_blueprint_and_backups("bp.yaml") is True
    assert not (tmp_path / "bp.yaml.bak.1").exists()


def test_bare_filename_guarded_cleanup_accepts_backup_path_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guarded cleanup matches hashes keyed by ``backup_path`` spelling.

    The directory scan spells a bare backup ``./bp.yaml.bak.1`` while
    ``backup_path`` returns ``bp.yaml.bak.1``; lookup must normalize the
    spelling instead of rejecting a valid reviewed backup.
    """
    monkeypatch.chdir(tmp_path)
    backup = tmp_path / "bp.yaml.bak.1"
    backup.write_bytes(b"reviewed")
    digest = BlueprintFileStore.hash_file_if_regular(str(backup))
    assert digest is not None
    hashes = {BlueprintFileStore.backup_path("bp.yaml", 1): digest}

    assert (
        BlueprintFileStore.remove_blueprint_and_backups(
            "bp.yaml",
            FileRevisionPrecondition.missing(),
            True,
            backup_hashes=hashes,
        )
        is True
    )
    assert not backup.exists()


def test_remove_claim_rename_vanish_is_revision_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file vanishing before the claim rename is a revision mismatch.

    Without a retained claim the submission never proved ownership of
    the reviewed revision, so it must not fall through as a successful
    existing-file removal (which would admit backup cleanup in the
    same submission).
    """
    target = tmp_path / "bp.yaml"
    target.write_text("reviewed\n", encoding="utf-8")
    backup = tmp_path / "bp.yaml.bak.1"
    backup.write_text("backup\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_replace = os.replace
    target_str = str(target)

    def vanish_then_replace(source, destination):
        """Delete the target just as the claim rename starts."""
        if source == target_str:
            target.unlink()
        return real_replace(source, destination)

    monkeypatch.setattr(os, "replace", vanish_then_replace)
    with pytest.raises(FileRevisionMismatchError, match="deleted after"):
        BlueprintFileStore.remove_blueprint_and_backups(
            target_str,
            precondition,
            True,
            retained_active_claim={},
        )
    assert backup.exists()


def test_read_revision_snapshot_binds_bytes_to_precondition(tmp_path: Path) -> None:
    """The snapshot precondition hashes the exact bytes that were read."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev-A\r\n", encoding="utf-8")
    text, precondition = BlueprintFileStore.read_revision_snapshot(str(target))
    assert text == "rev-A\r\n"
    assert precondition.content_hash == BlueprintFileStore._hash_file(str(target))
    target.write_text("rev-B\n", encoding="utf-8")
    assert precondition != BlueprintFileStore.capture_precondition(str(target))


def test_claim_recovery_matches_exact_target_only(tmp_path: Path) -> None:
    """A dot-extended sibling's claim never restores onto the shorter name."""
    claim = tmp_path / ".bp.yaml.extra.yaml.deadbeef.delete"
    claim.write_text("extended\n", encoding="utf-8")
    BlueprintFileStore._recover_orphaned_claims(str(tmp_path / "bp.yaml"))
    assert not (tmp_path / "bp.yaml").exists()
    assert claim.exists()
    BlueprintFileStore._recover_orphaned_claims(str(tmp_path / "bp.yaml.extra.yaml"))
    assert (tmp_path / "bp.yaml.extra.yaml").read_text(encoding="utf-8") == "extended\n"


def test_backup_scan_distinguishes_missing_dir_from_inspection_error(
    tmp_path: Path, monkeypatch
) -> None:
    """Only a missing directory scans empty; other failures propagate."""
    missing = tmp_path / "absent" / "bp.yaml"
    assert BlueprintFileStore._find_backup_files(str(missing), strict=True) == []

    def denied_scandir(_path):
        """Simulate a parent directory that cannot be inspected."""
        raise PermissionError("denied")

    monkeypatch.setattr(os, "scandir", denied_scandir)
    with pytest.raises(OSError, match="denied"):
        BlueprintFileStore._find_backup_files(str(tmp_path / "bp.yaml"), strict=True)


def test_claim_scan_failure_blocks_deletion_without_mutation(tmp_path: Path, monkeypatch) -> None:
    """A failed claim scan fails closed instead of reporting deletion."""
    target = tmp_path / "bp.yaml"
    target.write_text("reviewed\n", encoding="utf-8")
    (tmp_path / "bp.yaml.bak.1").write_text("backup\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_scandir = os.scandir
    calls = {"count": 0}

    def flaky_scandir(path):
        """Fail the claim scans, then delegate to the real scan."""
        calls["count"] += 1
        if calls["count"] <= 2:
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", flaky_scandir)
    assert BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition) is False
    assert target.read_text(encoding="utf-8") == "reviewed\n"
    assert (tmp_path / "bp.yaml.bak.1").exists()


def test_hard_link_probe_cleanup_failure_propagates(tmp_path: Path, monkeypatch) -> None:
    """A retained probe after linking is an error, never silently swallowed."""
    source = tmp_path / "src.yaml"
    source.write_text("content\n", encoding="utf-8")
    real_remove = os.remove
    probe_removals = {"count": 0}

    def flaky_remove(path):
        """Fail only the post-link probe removal."""
        if ".bp-link-probe." in str(path):
            probe_removals["count"] += 1
            if probe_removals["count"] == 2:
                raise PermissionError("denied")
        return real_remove(path)

    monkeypatch.setattr(os, "remove", flaky_remove)
    with pytest.raises(OSError, match="denied"):
        BlueprintFileStore._ensure_hard_link_support(str(source), str(tmp_path))
    assert list(tmp_path.glob(".bp-link-probe.*"))


def test_claim_parser_requires_yaml_target(tmp_path: Path) -> None:
    """Non-YAML claim-shaped names are never discovered as blueprints."""
    assert BlueprintFileStore._parse_claim_target_name(".notes.txt.deadbeef.delete") is None
    assert BlueprintFileStore._parse_claim_target_name(".a.yaml.déàdbeef.delete") is None
    assert BlueprintFileStore._parse_claim_target_name(".a.extra.yaml.deadbeef.delete") == (
        "a.extra.yaml"
    )
    notes_claim = tmp_path / ".notes.txt.deadbeef.delete"
    notes_claim.write_text("notes\n", encoding="utf-8")
    assert BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path)) == 0
    assert not (tmp_path / "notes.txt").exists()
    assert notes_claim.exists()


def test_backup_suffix_requires_ascii_decimal(tmp_path: Path) -> None:
    """Skip numeric lookalikes without dropping standard numbered backups."""
    target = tmp_path / "bp.yaml"
    valid = tmp_path / "bp.yaml.bak.1"
    valid.touch()
    (tmp_path / "bp.yaml.bak.²").touch()
    (tmp_path / "bp.yaml.bak.\N{ARABIC-INDIC DIGIT ONE}").touch()
    assert BlueprintFileStore._find_backup_files(str(target), strict=True) == [(1, str(valid))]


def test_backup_cleanup_cannot_succeed_with_unresolved_claim(tmp_path: Path, monkeypatch) -> None:
    """A failed backup recovery must block deletion until the claim can be resolved."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    claim = tmp_path / ".bp.yaml.bak.1.deadbeef.delete"
    claim.write_bytes(b"reviewed backup\r\n")
    with monkeypatch.context() as failure:

        def fail_link(*_args, **_kwargs):
            """Simulate an unresolved backup claim."""
            raise OSError("backup link failed")

        failure.setattr(os, "link", fail_link)
        assert not BlueprintFileStore.remove_blueprint_and_backups(
            str(target), FileRevisionPrecondition.missing()
        )
        assert claim.read_bytes() == b"reviewed backup\r\n"
    assert BlueprintFileStore.remove_blueprint_and_backups(
        str(target), FileRevisionPrecondition.missing()
    )
    assert BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path)) == 0
    assert not claim.exists()
    assert not backup.exists()


def test_backup_cleanup_verifies_claim_after_replacement(tmp_path: Path, monkeypatch) -> None:
    """A replacement just before the claim survives guarded backup cleanup."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    backup.write_bytes(b"reviewed")
    digest = BlueprintFileStore._hash_file(str(backup))
    real_replace = os.replace

    def replace_backup_then_claim(source, destination):
        """Swap the backup just as cleanup takes ownership."""
        if source == str(backup):
            new = tmp_path / "external"
            new.write_bytes(b"newer")
            real_replace(new, source)
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace_backup_then_claim)
    assert not BlueprintFileStore.remove_blueprint_and_backups(
        str(target), FileRevisionPrecondition.missing(), backup_hashes={str(backup): digest}
    )
    assert backup.read_bytes() == b"newer"


def test_install_rejects_unsupported_hard_links_before_claim(tmp_path: Path, monkeypatch) -> None:
    """Without hard-link support the install fails before touching the target."""
    target = tmp_path / "bp.yaml"
    target.write_text("original\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))

    def failing_link(*_args, **_kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", failing_link)
    with pytest.raises(OSError, match="Hard links are required"):
        BlueprintFileStore.install(
            str(target),
            "replacement\n",
            max_backups=1,
            create_backup=False,
            precondition=precondition,
        )
    assert target.read_text(encoding="utf-8") == "original\n"
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".delete")] == []


def test_recover_discovered_claims_finds_unpersisted_blueprint(tmp_path: Path) -> None:
    """Startup discovery recovers a claim whose path was never persisted."""
    domain_dir = tmp_path / "automation" / "sub"
    domain_dir.mkdir(parents=True)
    claim = domain_dir / ".orphan.yaml.deadbeef.delete"
    claim.write_text("recovered\n", encoding="utf-8")
    recovered = BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert recovered == 1
    assert (domain_dir / "orphan.yaml").read_text(encoding="utf-8") == "recovered\n"
    assert not claim.exists()


def test_temp_path_resolves_symlink_before_parent_traversal(tmp_path: Path) -> None:
    """The staging directory must be on the target side of the alias."""
    child = tmp_path / "other" / "child"
    child.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(child)
    descriptor, temp = BlueprintFileStore._new_temp_path(str(alias / ".." / "bp.yaml"))
    os.close(descriptor)
    assert Path(temp).parent.samefile(child.parent)


def test_new_temp_path_syncs_newly_created_directories(tmp_path: Path, monkeypatch) -> None:
    """Installing into a fresh directory chain fsyncs each new parent."""
    import custom_components.blueprints_updater.file_store as file_store_module

    synced: list[str] = []
    real_fsync_dir = file_store_module._fsync_dir

    def tracking_fsync(directory):
        synced.append(str(directory))
        return real_fsync_dir(directory)

    monkeypatch.setattr(file_store_module, "_fsync_dir", tracking_fsync)
    target = tmp_path / "new" / "sub" / "bp.yaml"
    BlueprintFileStore.install(
        str(target),
        "blueprint:\n  name: New\n",
        max_backups=1,
        create_backup=False,
        precondition=FileRevisionPrecondition.missing(),
    )
    assert target.exists()
    assert str(tmp_path / "new") in synced
    assert str(tmp_path) in synced


def test_write_temp_encoding_failure_allocates_no_temp(tmp_path: Path, monkeypatch) -> None:
    """Unencodable content fails before any temporary file is created."""
    created: list[object] = []
    real_new_temp = BlueprintFileStore._new_temp_path

    def tracking_new_temp(file_path):
        created.append(file_path)
        return real_new_temp(file_path)

    monkeypatch.setattr(BlueprintFileStore, "_new_temp_path", staticmethod(tracking_new_temp))
    with pytest.raises(UnicodeEncodeError):
        BlueprintFileStore._write_temp(str(tmp_path / "bp.yaml"), "bad \udcff content")
    assert created == []


def test_unknown_presence_leaves_claim_recoverable(tmp_path: Path, monkeypatch) -> None:
    """A stat error must not supersede the only copy of a claimed blueprint."""
    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    real_stat = os.stat
    failing = {"enabled": True}

    def flaky_stat(path, *args, **kwargs):
        """Raise PermissionError for the target while simulating the outage."""
        if failing["enabled"] and str(path) == str(target):
            raise PermissionError("denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", flaky_stat)
    BlueprintFileStore._recover_orphaned_claims(str(target))
    assert claim.exists()
    failing["enabled"] = False
    assert not target.exists()
    assert BlueprintFileStore._recover_orphaned_claims(str(target)) is True
    assert target.read_text(encoding="utf-8") == "claimed\n"


def test_discovered_recovery_counts_only_actual_restores(tmp_path: Path) -> None:
    """A superseded claim under an occupied target is not counted recovered."""
    domain_dir = tmp_path / "automation"
    domain_dir.mkdir()
    target = domain_dir / "bp.yaml"
    target.write_text("newer\n", encoding="utf-8")
    claim = domain_dir / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    assert BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path)) == 0
    assert target.read_text(encoding="utf-8") == "newer\n"
    assert not claim.exists()


@pytest.mark.parametrize("install", [True, False])
def test_claim_rejects_directory_swap(tmp_path: Path, monkeypatch, install: bool) -> None:
    """A directory arriving at rename time stays in place with its contents."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    replace = os.replace

    def swap_before_rename(source, destination):
        """Swap only after the revision precheck has passed."""
        if source == str(target):
            target.unlink()
            target.mkdir()
            (target / "child").write_bytes(b"new")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", swap_before_rename)
    if install:
        with pytest.raises(FileRevisionMismatchError):
            BlueprintFileStore.install(str(target), "replacement", 0, False, reviewed)
    else:
        with pytest.raises(FileRevisionMismatchError):
            BlueprintFileStore.remove_blueprint_and_backups(str(target), reviewed)
    assert (target / "child").read_bytes() == b"new"
    assert list(tmp_path.iterdir()) == [target]


def test_recovery_discards_unused_claim_guard(tmp_path: Path) -> None:
    """An interrupted reservation is never restored as a blueprint."""
    guard = tmp_path / ".bp.yaml.deadbeef.delete"
    guard.symlink_to(guard.name)
    BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert not list(tmp_path.iterdir())


def test_claim_revision_path_creates_no_placeholder(tmp_path: Path) -> None:
    """Claim-name allocation leaves the directory untouched until the rename."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev\n", encoding="utf-8")
    claim_path = BlueprintFileStore._claim_revision_path(str(target))
    assert not os.path.lexists(claim_path)
    assert [entry.name for entry in tmp_path.iterdir()] == ["bp.yaml"]
    assert BlueprintFileStore._parse_claim_target_name(os.path.basename(claim_path)) == "bp.yaml"


def test_ancestor_sync_failure_is_retried_on_next_install(tmp_path: Path, monkeypatch) -> None:
    """A failed ancestor fsync is not lost once the directories exist."""
    import custom_components.blueprints_updater.file_store as file_store_module

    real_fsync_dir = file_store_module._fsync_dir
    state = {"failed": False}
    synced: list[str] = []

    def flaky_fsync(directory):
        """Fail the first sync of the created parent directory only."""
        synced.append(str(directory))
        if not state["failed"] and str(directory) == str(tmp_path):
            state["failed"] = True
            raise OSError(errno.EIO, "io error")
        return real_fsync_dir(directory)

    monkeypatch.setattr(file_store_module, "_fsync_dir", flaky_fsync)
    target = tmp_path / "new" / "bp.yaml"
    with pytest.raises(OSError, match="io error"):
        BlueprintFileStore.install(
            str(target),
            "blueprint:\n  name: New\n",
            max_backups=1,
            create_backup=False,
            precondition=FileRevisionPrecondition.missing(),
        )
    assert state["failed"] is True
    synced.clear()
    BlueprintFileStore.install(
        str(target),
        "blueprint:\n  name: New\n",
        max_backups=1,
        create_backup=False,
        precondition=FileRevisionPrecondition.missing(),
    )
    assert target.exists()
    # The retry re-syncs the ancestor chain instead of treating the
    # failed first sync as settled once the directories exist.
    assert str(tmp_path) in synced


def test_install_claim_retirement_failure_is_committed_error(tmp_path: Path, monkeypatch) -> None:
    """An unremovable claim after commit reports a committed recovery outcome."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev-A\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_remove = os.remove

    def failing_claim_remove(path, *args, **kwargs):
        """Fail only the post-commit removal of the old claim."""
        if str(path).endswith(".delete") and target.exists():
            raise OSError("cannot unlink claim")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(os, "remove", failing_claim_remove)
    with pytest.raises(FileReplacementVerificationError) as exc_info:
        BlueprintFileStore.install(str(target), "rev-B\n", 1, False, precondition=precondition)
    assert exc_info.value.committed is True
    assert target.read_text(encoding="utf-8") == "rev-B\n"


@pytest.mark.parametrize("operation", ["link", "symlink"])
def test_install_link_rejection_preserves_backup_history(
    tmp_path: Path, monkeypatch, operation
) -> None:
    """Unsupported filesystems reject before backup rotation mutates history."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev-A\n", encoding="utf-8")
    (tmp_path / "bp.yaml.bak.1").write_text("old-backup\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))

    def failing_link(*_args, **_kwargs):
        """Simulate a filesystem without hard-link support."""
        raise OSError("Operation not permitted")

    monkeypatch.setattr(os, operation, failing_link)
    with pytest.raises(OSError, match=r"Hard links are required|Operation not permitted"):
        BlueprintFileStore.install(str(target), "rev-B\n", 1, True, precondition=precondition)
    assert (tmp_path / "bp.yaml.bak.1").read_text(encoding="utf-8") == "old-backup\n"
    assert target.read_text(encoding="utf-8") == "rev-A\n"


def test_read_revision_snapshot_eloop_is_mismatch(tmp_path: Path, monkeypatch) -> None:
    """ELOOP from ``O_NOFOLLOW`` (racing symlink) is a revision mismatch."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev\n", encoding="utf-8")

    def failing_open(*_args, **_kwargs):
        """Simulate a symlink landing between the precheck and open."""
        raise OSError(errno.ELOOP, "Too many levels of symbolic links")

    monkeypatch.setattr(os, "open", failing_open)
    with pytest.raises(FileRevisionMismatchError):
        BlueprintFileStore.read_revision_snapshot(str(target))


def test_read_revision_snapshot_other_oserror_propagates(tmp_path: Path, monkeypatch) -> None:
    """Non-ELOOP open failures propagate unchanged from the snapshot read."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev\n", encoding="utf-8")

    def failing_open(*_args, **_kwargs):
        """Simulate a permission failure opening the target."""
        raise PermissionError("denied")

    monkeypatch.setattr(os, "open", failing_open)
    with pytest.raises(PermissionError, match="denied"):
        BlueprintFileStore.read_revision_snapshot(str(target))


def test_link_claim_into_place_keeps_claim_when_sync_fails(tmp_path: Path, monkeypatch) -> None:
    """A failed directory sync after linking keeps the only durable copy."""
    import custom_components.blueprints_updater.file_store as file_store_module

    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")

    def failing_fsync(_directory):
        """Simulate a genuine directory-sync failure."""
        raise OSError(errno.EIO, "io error")

    monkeypatch.setattr(file_store_module, "_fsync_dir", failing_fsync)
    assert BlueprintFileStore._link_claim_into_place(str(claim), str(target)) is False
    assert claim.exists()
    assert target.read_text(encoding="utf-8") == "claimed\n"


def test_grouped_recovery_tolerates_scan_failure(tmp_path: Path, monkeypatch) -> None:
    """A directory scan failure during grouped recovery is logged, not fatal."""
    target = tmp_path / "bp.yaml"

    def failing_scandir(*_args, **_kwargs):
        """Simulate an unreadable directory."""
        raise OSError("denied")

    monkeypatch.setattr(os, "scandir", failing_scandir)
    BlueprintFileStore.recover_orphaned_claims([str(target)])
    with pytest.raises(OSError, match="denied"):
        BlueprintFileStore.find_orphaned_claims([str(target)])


def test_claim_revision_path_exhaustion_raises(tmp_path: Path, monkeypatch) -> None:
    """Exhausted claim-name allocation fails closed instead of colliding."""
    monkeypatch.setattr(os.path, "lexists", lambda _path: True)
    with pytest.raises(OSError, match="unique claim path"):
        BlueprintFileStore._claim_revision_path(str(tmp_path / "bp.yaml"))


def test_delete_refuses_when_supersede_of_old_claim_fails(tmp_path: Path, monkeypatch) -> None:
    """A claim that cannot leave the recovery namespace blocks deletion."""
    target = tmp_path / "bp.yaml"
    target.write_text("new-active\n", encoding="utf-8")
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("old-claimed\n", encoding="utf-8")
    real_replace = os.replace

    def failing_supersede(source, destination):
        """Fail only the rename that retires a superseded claim."""
        if str(destination).endswith(".superseded"):
            raise OSError(errno.EIO, "io error")
        return real_replace(source, destination)

    monkeypatch.setattr(os, "replace", failing_supersede)
    precondition = BlueprintFileStore.capture_precondition(str(target))
    assert BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition) is False
    assert target.read_text(encoding="utf-8") == "new-active\n"
    assert claim.read_text(encoding="utf-8") == "old-claimed\n"


def test_delete_refuses_when_absent_target_claim_cannot_relink(tmp_path: Path, monkeypatch) -> None:
    """An unrestorable claim blocks backup cleanup instead of resurrecting later."""
    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    backup = tmp_path / "bp.yaml.bak.1"
    backup.write_text("backup\n", encoding="utf-8")

    def failing_link(*_args, **_kwargs):
        """Simulate a hard-link failure while relinking the claim."""
        raise OSError(errno.EIO, "io error")

    monkeypatch.setattr(os, "link", failing_link)
    result = BlueprintFileStore.remove_blueprint_and_backups(
        str(target), FileRevisionPrecondition.missing()
    )
    assert result is False
    assert not target.exists()
    assert claim.exists()
    assert backup.exists()


def test_startup_recovers_active_claim_from_unaccepted_deletion(tmp_path: Path) -> None:
    """Before acceptance the reviewed bytes remain recoverable without backups."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed\r\n")
    claims: dict[str, str] = {}
    assert BlueprintFileStore.remove_blueprint_and_backups(
        str(target),
        BlueprintFileStore.capture_precondition(str(target)),
        remove_backups=False,
        retained_active_claim=claims,
    )
    assert not target.exists()
    assert Path(claims[str(target)]).read_bytes() == b"reviewed\r\n"
    assert BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path)) == 1
    assert target.read_bytes() == b"reviewed\r\n"


@pytest.mark.parametrize("create_backup", [False, True])
def test_install_waits_for_orphaned_claim(tmp_path: Path, monkeypatch, create_backup):
    """An unresolved claim blocks installs with and without backups."""
    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_bytes(b"previous")

    with monkeypatch.context() as fault:
        fault.setattr(os, "link", MagicMock(side_effect=OSError("cannot relink")))
        with pytest.raises(OSError, match="Unrecovered claim"):
            BlueprintFileStore.install(str(target), "new", 1, create_backup=create_backup)
    assert not target.exists()
    assert claim.read_bytes() == b"previous"
    BlueprintFileStore.install(str(target), "new", 1, create_backup=create_backup)
    assert target.read_bytes() == b"new"
    assert not claim.exists()


def test_delete_detects_edit_through_retained_descriptor(tmp_path: Path, monkeypatch) -> None:
    """An edit through a pre-claim descriptor is detected before unlinking."""
    target = tmp_path / "bp.yaml"
    target.write_text("reviewed\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    descriptor = os.open(str(target), os.O_RDWR)
    real_verify = BlueprintFileStore._verify_current_revision
    edited = {"done": False}

    def racing_verify(path, expected):
        """Edit the claimed inode through the retained descriptor once."""
        result = real_verify(path, expected)
        if str(path).endswith(".delete") and not edited["done"]:
            edited["done"] = True
            os.pwrite(descriptor, b"EVIL", 0)
        return result

    monkeypatch.setattr(BlueprintFileStore, "_verify_current_revision", staticmethod(racing_verify))
    try:
        with pytest.raises(FileRevisionMismatchError):
            BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition)
    finally:
        os.close(descriptor)
    assert target.read_text(encoding="utf-8") == "EVILewed\n"
    assert not list(tmp_path.glob(".*.delete"))


def test_delete_reverify_oserror_restores_and_returns_false(tmp_path: Path, monkeypatch) -> None:
    """An OS error at the pre-unlink re-verification restores the claim."""
    target = tmp_path / "bp.yaml"
    target.write_text("reviewed\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_verify = BlueprintFileStore._verify_current_revision
    claim_verifies = {"count": 0}

    def flaky_verify(path, expected):
        """Fail the second claim verification with an OS error."""
        if str(path).endswith(".delete"):
            claim_verifies["count"] += 1
            if claim_verifies["count"] == 2:
                raise PermissionError("denied")
        return real_verify(path, expected)

    monkeypatch.setattr(BlueprintFileStore, "_verify_current_revision", staticmethod(flaky_verify))
    assert BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition) is False
    assert target.read_text(encoding="utf-8") == "reviewed\n"
    assert not list(tmp_path.glob(".*.delete"))


def test_install_detects_edit_through_retained_descriptor(tmp_path: Path, monkeypatch) -> None:
    """A post-commit edit of the claimed inode preserves the claim for recovery."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev-A\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    descriptor = os.open(str(target), os.O_RDWR)
    real_verify = BlueprintFileStore._verify_current_revision
    edited = {"done": False}

    def racing_verify(path, expected):
        """Edit the claimed inode through the retained descriptor once."""
        result = real_verify(path, expected)
        if str(path).endswith(".delete") and not edited["done"]:
            edited["done"] = True
            os.pwrite(descriptor, b"EVIL", 0)
        return result

    monkeypatch.setattr(BlueprintFileStore, "_verify_current_revision", staticmethod(racing_verify))
    try:
        with pytest.raises(FileReplacementVerificationError) as exc_info:
            BlueprintFileStore.install(str(target), "rev-B\n", 0, False, precondition=precondition)
    finally:
        os.close(descriptor)
    assert exc_info.value.committed is True
    assert target.read_text(encoding="utf-8") == "rev-B\n"
    claims = list(tmp_path.glob(".*.delete"))
    assert len(claims) == 1
    assert claims[0].read_text(encoding="utf-8") == "EVILA\n"


def test_remove_backup_inspection_failure_returns_false(tmp_path: Path, monkeypatch) -> None:
    """An uninspectable backup blocks the deletion success claim."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    backup.write_text("backup\n", encoding="utf-8")
    other = tmp_path / "bp.yaml.bak.2"
    other.write_bytes(b"inspectable")
    with os.scandir(tmp_path) as entries:
        inspectable = next(entry for entry in entries if entry.name == other.name)

    class FakeEntry:
        """Directory entry whose inspection fails."""

        name = "bp.yaml.bak.1"
        path = str(backup)

        def is_symlink(self):
            """The slot is a regular backup."""
            return False

        def is_file(self):
            """Simulate an inspection failure."""
            raise OSError(errno.EIO, "io error")

    class FakeScandir:
        """Context manager yielding the failing backup entry."""

        def __enter__(self):
            """Return the fake entries."""
            return iter([inspectable, FakeEntry()])

        def __exit__(self, *_args):
            """Close the fake scan."""
            return False

    monkeypatch.setattr(os, "scandir", lambda _path: FakeScandir())
    result = BlueprintFileStore.remove_blueprint_and_backups(
        str(target), FileRevisionPrecondition.missing()
    )
    assert result is False
    assert backup.exists()
    assert other.read_bytes() == b"inspectable"


@pytest.mark.parametrize("stat_fails", [False, True])
def test_install_incomplete_rollback_is_not_committed(
    tmp_path: Path, monkeypatch, stat_fails: bool
) -> None:
    """A failed rollback stays recoverable even if stat cannot confirm absence."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev-A\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_link = os.link
    real_lstat = os.lstat
    link_failures = 0
    stat_error_injected = False

    def failing_commit_link(source, destination):
        """Fail every link into the active path."""
        nonlocal link_failures
        if str(destination) == str(target):
            link_failures += 1
            raise OSError(errno.EIO, "commit link failed")
        return real_link(source, destination)

    def failing_lstat(path, *args, **kwargs):
        """Return an I/O error after both the commit link and rollback fail."""
        nonlocal stat_error_injected
        if stat_fails and str(path) == str(target) and link_failures >= 2:
            stat_error_injected = True
            raise OSError(errno.EIO, "stat after rollback failed")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "link", failing_commit_link)
    monkeypatch.setattr(os, "lstat", failing_lstat)
    with pytest.raises(FileClaimRollbackIncompleteError) as exc_info:
        BlueprintFileStore.install(
            str(target),
            "rev-B\n",
            max_backups=0,
            create_backup=False,
            precondition=precondition,
        )
    # The replacement never landed: no committed marking, claim preserved.
    assert exc_info.value.committed is False
    assert not isinstance(exc_info.value, FileReplacementVerificationError)
    assert stat_error_injected is stat_fails
    monkeypatch.undo()
    assert not target.exists()
    claims = [entry.name for entry in tmp_path.iterdir() if entry.name.endswith(".delete")]
    assert len(claims) == 1
    assert (tmp_path / claims[0]).read_text(encoding="utf-8") == "rev-A\n"
    # Recovery relinks the claimed prior revision before any reload path.
    assert BlueprintFileStore._recover_orphaned_claims(str(target)) is True
    assert target.read_text(encoding="utf-8") == "rev-A\n"


def test_install_rollback_link_keeps_recovery_pending_when_sync_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """A present active name is not proof that the rollback link is durable."""
    target = tmp_path / "bp.yaml"
    target.write_text("reviewed\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_link = os.link
    rollback_linked = False

    def fail_install_link(source, destination, **kwargs):
        """Fail only the link from the install temp file to the active target."""
        nonlocal rollback_linked
        if destination == str(target):
            if not source.endswith(".delete"):
                raise OSError(errno.EIO, "install link failed")
            rollback_linked = True
        return real_link(source, destination, **kwargs)

    def fail_rollback_sync(directory):
        """Fail directory sync after the rollback link lands."""
        if rollback_linked:
            raise OSError(errno.EIO, "rollback sync failed")
        return _fsync_dir(directory)

    monkeypatch.setattr(os, "link", fail_install_link)
    monkeypatch.setattr(
        "custom_components.blueprints_updater.file_store._fsync_dir", fail_rollback_sync
    )
    with pytest.raises(FileClaimRollbackIncompleteError):
        BlueprintFileStore.install(str(target), "new\n", 0, False, precondition)
    (claim,) = tmp_path.glob(".*.delete")
    assert claim.samefile(target)
    assert claim.read_text(encoding="utf-8") == "reviewed\n"


def test_recovery_retires_superseded_claim_at_name_limit(tmp_path: Path) -> None:
    """A maximum-length existing claim can be retired outside recovery."""
    name_max = os.pathconf(tmp_path, "PC_NAME_MAX")
    target = tmp_path / ("b" * (name_max - 17 - len(".yaml")) + ".yaml")
    claim = tmp_path / f".{target.name}.deadbeef.delete"
    target.write_text("replacement\n", encoding="utf-8")
    claim.write_text("claimed\n", encoding="utf-8")

    BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert not claim.exists()
    retired = claim.with_suffix(".old")
    assert retired.read_text(encoding="utf-8") == "claimed\n"
    assert target.read_text(encoding="utf-8") == "replacement\n"


def test_missing_sync_cannot_confirm_new_names(tmp_path: Path, monkeypatch) -> None:
    """A vanished parent cannot prove an install or retire a recovery claim."""
    target = tmp_path / "bp.yaml"
    monkeypatch.setattr(
        "custom_components.blueprints_updater.file_store._fsync_dir", lambda _: None
    )
    with pytest.raises(FileReplacementVerificationError, match="directory sync"):
        BlueprintFileStore.install(
            str(target), "new", 0, False, precondition=FileRevisionPrecondition.missing()
        )
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    target.rename(claim)
    assert not BlueprintFileStore._recover_orphaned_claims(str(target))
    assert claim.samefile(target)
    assert not BlueprintFileStore._recover_orphaned_claims(str(target))
    assert claim.exists()


@pytest.mark.parametrize("length", [7, 200, 238])
@pytest.mark.parametrize("directory", [False, True])
def test_retained_backup_link_recovery_checks_the_link_revision(
    tmp_path: Path, length: int, directory: bool, monkeypatch
) -> None:
    """Restart recovers only the reviewed backup link, even if dangling."""
    target = tmp_path / ("b" * (length - 5) + ".yaml")
    backup = Path(f"{target}.bak.1")
    backup.symlink_to("missing")
    claims: dict[str, str] = {}
    assert BlueprintFileStore.remove_blueprint_and_backups(
        str(target),
        FileRevisionPrecondition.missing(),
        backup_hashes={str(backup): "symlink:missing"},
        retained_backup_claims=claims,
    )
    claim = Path(claims[str(backup)])
    # A migrated directory may now have room for a longer claim name.
    monkeypatch.setattr(os, "pathconf", lambda *_args: 512)
    claim.unlink()
    claim.symlink_to("changed")
    assert not BlueprintFileStore.recover_backup_claims(str(target))
    assert not backup.is_symlink()
    claim.unlink()
    claim.symlink_to("missing")
    if directory:
        (tmp_path / "missing").mkdir()
    BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert backup.readlink() == Path("missing")
    assert not BlueprintFileStore.find_backup_claims(str(target))


@pytest.mark.parametrize("name", ["bp.yaml.bak.1", ".bp.yaml.bak.1.deadbeef.delete"])
def test_retirement_rechecks_backups_after_sync(tmp_path: Path, monkeypatch, name: str) -> None:
    """A late backup is preserved and prevents successful retirement."""
    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_bytes(b"reviewed")
    revision = BlueprintFileStore.capture_precondition(str(claim))
    backup = tmp_path / name

    def create_backup(directory):
        """Publish a new slot while the deletion is being confirmed."""
        synced = _fsync_dir(directory)
        backup.write_bytes(b"new")
        return synced

    monkeypatch.setattr("custom_components.blueprints_updater.file_store._fsync_dir", create_backup)
    with pytest.raises(OSError, match="New backup appeared"):
        BlueprintFileStore.retire_deletion_claims(str(target), {str(target): str(claim)}, revision)
    assert not claim.exists()
    assert backup.read_bytes() == b"new"


def test_retirement_rechecks_active_after_namespace_scan(tmp_path: Path, monkeypatch) -> None:
    """A replacement during the final backup scan prevents confirmation."""
    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_bytes(b"reviewed")
    revision = BlueprintFileStore.capture_precondition(str(claim))

    def scan(_path):
        """Only recreate the target after the active claim has been retired."""
        if not claim.exists():
            target.write_bytes(b"replacement")
        return {}

    monkeypatch.setattr(BlueprintFileStore, "find_backup_claims", scan)
    with pytest.raises(FileDeletionSyncError):
        BlueprintFileStore.retire_deletion_claims(str(target), {str(target): str(claim)}, revision)
    assert target.read_bytes() == b"replacement"


@pytest.mark.parametrize("scan", ["_backup_namespace_remaining", "find_backup_claims"])
def test_retirement_scan_failure_after_unlink(tmp_path: Path, monkeypatch, scan) -> None:
    """An unreadable namespace is not proof of a competing backup."""
    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_bytes(b"reviewed")
    revision = BlueprintFileStore.capture_precondition(str(claim))
    inspect = getattr(BlueprintFileStore, scan)

    def fail_after_unlink(path, **kwargs):
        """Fail the final inspection only."""
        if not claim.exists():
            raise PermissionError("scan denied")
        return inspect(path, **kwargs)

    monkeypatch.setattr(BlueprintFileStore, scan, fail_after_unlink)
    with pytest.raises(FileDeletionSyncError, match="scan denied"):
        BlueprintFileStore.retire_deletion_claims(str(target), {str(target): str(claim)}, revision)


def test_retirement_requires_confirmed_directory_sync(tmp_path: Path, monkeypatch) -> None:
    """A directory that disappears after unlink cannot confirm retirement."""
    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_bytes(b"reviewed")
    revision = BlueprintFileStore.capture_precondition(str(claim))
    monkeypatch.setattr(
        "custom_components.blueprints_updater.file_store._fsync_dir", lambda _: None
    )
    with pytest.raises(FileDeletionSyncError, match="Directory sync not confirmed"):
        BlueprintFileStore.retire_deletion_claims(str(target), {str(target): str(claim)}, revision)
    assert not claim.exists()


def test_reoccupied_backup_supersedes_recoverable_link(tmp_path: Path) -> None:
    """A newer backup survives and the old link cannot reappear after deletion."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    claim = Path(BlueprintFileStore._backup_link_claim(str(backup), "symlink:old"))
    claim.symlink_to("old")
    backup.write_bytes(b"new")
    assert BlueprintFileStore.recover_backup_claims(str(target))
    assert backup.read_bytes() == b"new"
    assert Path(f"{claim}.superseded").readlink() == Path("old")
    backup.unlink()
    BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert not backup.is_symlink()


def test_long_active_claim_is_recoverable(tmp_path: Path) -> None:
    """A multibyte basename with room only for a compact claim survives restart."""
    limit = os.pathconf(tmp_path, "PC_NAME_MAX")
    target = tmp_path / ("b" * (limit - 10 - len("é.yaml".encode())) + "é.yaml")
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    claims: dict[str, str] = {}
    assert BlueprintFileStore.remove_blueprint_and_backups(
        str(target), reviewed, retained_active_claim=claims
    )
    assert not target.exists()
    assert claims[str(target)].endswith(".d")
    assert BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path)) == 1
    assert target.read_bytes() == b"reviewed"
    assert BlueprintFileStore.remove_blueprint_and_backups(str(target), reviewed)
    assert not list(tmp_path.iterdir())


def test_retained_backup_at_name_limit_can_be_recovered_and_retired(tmp_path: Path) -> None:
    """A compact claim preserves the exact backup slot and can be retired."""
    name_max = os.pathconf(tmp_path, "PC_NAME_MAX")
    target = tmp_path / ("b" * (name_max - 17 - len(".yaml")) + ".yaml")
    backup = str(target) + ".bak.10"
    Path(backup).write_text("backup\n", encoding="utf-8")
    hashes = {backup: BlueprintFileStore._hash_file(backup)}
    claims: dict[str, str] = {}

    def claim_backup() -> None:
        """Claim the existing backup through guarded deletion."""
        assert BlueprintFileStore.remove_blueprint_and_backups(
            str(target),
            FileRevisionPrecondition.missing(),
            backup_hashes=hashes,
            retained_backup_claims=claims,
        )
        assert BlueprintFileStore.find_backup_claims(str(target)) == {backup: [claims[backup]]}
        assert not Path(backup).exists()

    claim_backup()
    assert BlueprintFileStore.recover_backup_claims(str(target))
    assert Path(backup).read_text(encoding="utf-8") == "backup\n"
    claims.clear()
    claim_backup()
    BlueprintFileStore.retire_deletion_claims(str(target), claims, backup_hashes=hashes)
    assert not BlueprintFileStore.find_backup_claims(str(target))


def test_relink_keeps_claim_when_target_vanishes_during_sync(tmp_path: Path, monkeypatch) -> None:
    """A synced parent alone does not confirm that the restored name survived."""
    import custom_components.blueprints_updater.file_store as file_store_module

    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_bytes(b"original")

    def remove_restored_name(directory):
        """Unlink the freshly restored name before the real sync."""
        target.unlink()
        return _fsync_dir(directory)

    monkeypatch.setattr(file_store_module, "_fsync_dir", remove_restored_name)
    assert not BlueprintFileStore._recover_orphaned_claims(str(target))
    assert claim.read_bytes() == b"original"


def test_recovery_keeps_claim_when_active_changes_during_sync(tmp_path: Path, monkeypatch) -> None:
    """An active file removed during the sync keeps its claim recoverable."""
    import custom_components.blueprints_updater.file_store as file_store_module

    target = tmp_path / "bp.yaml"
    target.write_text("newer\n", encoding="utf-8")
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    real_fsync_dir = file_store_module._fsync_dir

    def deleting_fsync(directory):
        """Remove the active file while the recovery sync runs."""
        target.unlink(missing_ok=True)
        return real_fsync_dir(directory)

    monkeypatch.setattr(file_store_module, "_fsync_dir", deleting_fsync)
    BlueprintFileStore._recover_orphaned_claims(str(target))
    # The claim was not superseded on the strength of a vanished file.
    assert claim.exists()
    assert not (tmp_path / ".bp.yaml.deadbeef.delete.superseded").exists()
    assert not target.exists()

    # Replacement with a different inode during the sync also keeps the claim.
    target.write_text("newer\n", encoding="utf-8")

    def replacing_fsync(directory):
        """Replace the active file with a new inode during the sync."""
        sibling = tmp_path / "bp.yaml.replacement"
        sibling.write_text("replacement\n", encoding="utf-8")
        os.replace(sibling, target)
        return real_fsync_dir(directory)

    monkeypatch.setattr(file_store_module, "_fsync_dir", replacing_fsync)
    BlueprintFileStore._recover_orphaned_claims(str(target))
    assert claim.exists()
    assert not (tmp_path / ".bp.yaml.deadbeef.delete.superseded").exists()
    assert target.read_text(encoding="utf-8") == "replacement\n"

    monkeypatch.undo()
    # With a stable active file the claim is finally superseded, unwon.
    assert BlueprintFileStore._recover_orphaned_claims(str(target)) is False
    assert not claim.exists()
    assert (tmp_path / ".bp.yaml.deadbeef.delete.superseded").exists()
    assert target.read_text(encoding="utf-8") == "replacement\n"


def test_recovery_keeps_claim_when_stat_fails(tmp_path: Path, monkeypatch) -> None:
    """A stat failure comparing active and claim leaves the claim recoverable."""
    target = tmp_path / "bp.yaml"
    target.write_text("newer\n", encoding="utf-8")
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.write_text("claimed\n", encoding="utf-8")
    real_lstat = os.lstat

    def flaky_lstat(path, *args, **kwargs):
        """Fail stat of the claim while simulating the outage."""
        if str(path) == str(claim):
            raise OSError("stat failed")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", flaky_lstat)
    assert BlueprintFileStore._recover_orphaned_claims(str(target)) is False
    assert claim.exists()
    assert target.read_text(encoding="utf-8") == "newer\n"
    monkeypatch.undo()
    assert BlueprintFileStore._recover_orphaned_claims(str(target)) is False
    assert target.read_text(encoding="utf-8") == "newer\n"
    assert (tmp_path / ".bp.yaml.deadbeef.delete.superseded").exists()


def test_install_with_relative_target_path(tmp_path: Path, monkeypatch) -> None:
    """Installing via a relative path syncs the current directory chain."""
    monkeypatch.chdir(tmp_path)
    BlueprintFileStore.install(
        "sub/bp.yaml",
        "blueprint:\n  name: Relative\n",
        max_backups=1,
        create_backup=False,
        precondition=FileRevisionPrecondition.missing(),
    )
    assert (tmp_path / "sub" / "bp.yaml").read_text(encoding="utf-8") == (
        "blueprint:\n  name: Relative\n"
    )
    # A bare filename has no directory component to create or sync.
    BlueprintFileStore.install(
        "bp.yaml",
        "blueprint:\n  name: Bare\n",
        max_backups=1,
        create_backup=False,
        precondition=FileRevisionPrecondition.missing(),
    )
    assert (tmp_path / "bp.yaml").read_text(encoding="utf-8") == "blueprint:\n  name: Bare\n"


@pytest.mark.parametrize("entry", ["active", "backup", "absent"])
def test_unconfirmed_removal_requires_synced_retry(tmp_path: Path, monkeypatch, entry) -> None:
    """An unsupported sync cannot turn an unlink or absent retry into success."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    if entry != "absent":
        (target if entry == "active" else backup).write_bytes(b"reviewed")
    revision = BlueprintFileStore.capture_precondition(str(target))
    with monkeypatch.context() as fault:
        fault.setattr("custom_components.blueprints_updater.file_store._fsync_dir", lambda _: None)
        assert not BlueprintFileStore.remove_blueprint_and_backups(
            str(target), revision, remove_backups=entry == "backup"
        )
        assert not target.exists()
        assert not backup.exists()
        assert not BlueprintFileStore.remove_blueprint_and_backups(
            str(target), FileRevisionPrecondition.missing()
        )
    assert BlueprintFileStore.remove_blueprint_and_backups(
        str(target), FileRevisionPrecondition.missing()
    )


def test_remove_absent_without_backups_reports_fsync_failure(tmp_path: Path, monkeypatch) -> None:
    """A failed final sync in the no-backups phase reports removal unconfirmed."""
    import custom_components.blueprints_updater.file_store as file_store_module

    target = tmp_path / "bp.yaml"

    def failing_fsync(_directory):
        """Fail every directory sync."""
        raise OSError(errno.EIO, "io error")

    monkeypatch.setattr(file_store_module, "_fsync_dir", failing_fsync)
    result = BlueprintFileStore.remove_blueprint_and_backups(
        str(target),
        FileRevisionPrecondition.missing(),
        remove_backups=False,
    )
    assert result is False


def test_remove_final_sync_failure_after_backup_removal(tmp_path: Path, monkeypatch) -> None:
    """A failed sync after backup removal reports failure with backups gone."""
    import custom_components.blueprints_updater.file_store as file_store_module

    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    backup.write_text("backup\n", encoding="utf-8")

    def failing_fsync(_directory):
        """Fail every directory sync."""
        raise OSError(errno.EIO, "io error")

    monkeypatch.setattr(file_store_module, "_fsync_dir", failing_fsync)
    result = BlueprintFileStore.remove_blueprint_and_backups(
        str(target),
        FileRevisionPrecondition.missing(),
    )
    assert result is False
    assert not backup.exists()


def test_install_temp_cleanup_failure_only_warns(tmp_path: Path, monkeypatch) -> None:
    """An unremovable temp file after commit warns but the install succeeds."""
    target = tmp_path / "bp.yaml"
    real_remove = os.remove

    def flaky_remove(path, *args, **kwargs):
        """Fail removal of the temporary commit file only."""
        if str(path).endswith(".tmp"):
            raise OSError(errno.EIO, "cannot remove temp")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(os, "remove", flaky_remove)
    result = BlueprintFileStore.install(
        str(target),
        "blueprint:\n  name: New\n",
        max_backups=1,
        create_backup=False,
        precondition=FileRevisionPrecondition.missing(),
    )
    assert result.content_hash
    assert target.read_text(encoding="utf-8") == "blueprint:\n  name: New\n"


def test_new_temp_path_leaves_unrelated_pending_syncs_untouched(
    tmp_path: Path, monkeypatch
) -> None:
    """One chain's allocation neither syncs nor clears another chain's pending entry."""
    import custom_components.blueprints_updater.file_store as file_store_module

    other_dir = tmp_path / "other"
    other_dir.mkdir()
    BlueprintFileStore._pending_dir_syncs.add(str(other_dir))
    synced: list[str] = []
    real_fsync_dir = file_store_module._fsync_dir

    def tracking_fsync(directory):
        """Record synced directories for this allocation."""
        synced.append(str(directory))
        return real_fsync_dir(directory)

    monkeypatch.setattr(file_store_module, "_fsync_dir", tracking_fsync)
    try:
        target = tmp_path / "new" / "bp.yaml"
        BlueprintFileStore.install(
            str(target),
            "blueprint:\n  name: New\n",
            max_backups=1,
            create_backup=False,
            precondition=FileRevisionPrecondition.missing(),
        )
        assert target.exists()
        assert str(tmp_path) in synced
        assert str(other_dir) not in synced
        assert str(other_dir) in BlueprintFileStore._pending_dir_syncs
    finally:
        BlueprintFileStore._pending_dir_syncs.discard(str(other_dir))


def test_new_temp_path_workers_coordinate_shared_chain(tmp_path: Path, monkeypatch) -> None:
    """A worker paused before creation cannot lose its sync to a peer worker."""
    import threading

    import custom_components.blueprints_updater.file_store as file_store_module

    dir_a = tmp_path / "a_dir"
    dir_b = tmp_path / "b_dir"
    real_makedirs = os.makedirs
    real_fsync_dir = file_store_module._fsync_dir
    events: list[tuple[str, str]] = []
    paused = threading.Event()
    release = threading.Event()
    b_waiting_for_lock = threading.Event()
    shared_lock = BlueprintFileStore._pending_dir_sync_lock
    results: dict[str, object] = {}

    class RecordingLock:
        """Signal just before worker B attempts the shared acquisition."""

        def __enter__(self):
            """Acquire the real lock."""
            if threading.current_thread() is thread_b:
                b_waiting_for_lock.set()
            if not shared_lock.acquire(timeout=10):
                raise TimeoutError("Shared directory sync lock was not released")

        def __exit__(self, *_exc):
            """Release the real lock."""
            shared_lock.release()

    def gated_makedirs(name, *args, **kwargs):
        """Pause worker A after registering its pending sync, before creating."""
        if str(name) == str(dir_a) and not paused.is_set():
            paused.set()
            release.wait(timeout=10)
        result = real_makedirs(name, *args, **kwargs)
        events.append(("created", str(name)))
        return result

    def tracking_fsync(directory):
        """Record directory syncs in call order."""
        events.append(("synced", str(directory)))
        return real_fsync_dir(directory)

    def worker(label: str, directory: Path) -> None:
        """Allocate a temp file for one worker directory."""
        descriptor, temp_path = BlueprintFileStore._new_temp_path(str(directory / "bp.yaml"))
        os.close(descriptor)
        os.remove(temp_path)
        results[label] = "done"

    monkeypatch.setattr(os, "makedirs", gated_makedirs)
    monkeypatch.setattr(file_store_module, "_fsync_dir", tracking_fsync)
    monkeypatch.setattr(BlueprintFileStore, "_pending_dir_sync_lock", RecordingLock())
    thread_a = threading.Thread(target=worker, args=("a", dir_a))
    thread_b = threading.Thread(target=worker, args=("b", dir_b))
    thread_a.start()
    try:
        assert paused.wait(timeout=10)
        thread_b.start()
        assert b_waiting_for_lock.wait(timeout=10)
    finally:
        release.set()
        for thread in (thread_a, thread_b):
            if thread.ident is not None:
                thread.join(timeout=10)
        assert not thread_a.is_alive()
        assert not thread_b.is_alive()
    assert results == {"a": "done", "b": "done"}
    # The shared parent was synced only after each worker created its dir.
    assert [event for event in events if event[0] == "created" or event[1] == str(tmp_path)] == [
        ("created", str(dir_a)),
        ("synced", str(tmp_path)),
        ("created", str(dir_b)),
        ("synced", str(tmp_path)),
    ]
    assert str(tmp_path) not in BlueprintFileStore._pending_dir_syncs


@pytest.mark.parametrize("bare", [False, True])
def test_pending_sync_keys_normalized_for_relative_allocations(
    tmp_path: Path, monkeypatch, bare: bool
) -> None:
    """A relative allocation syncs a pending entry registered absolutely."""
    import custom_components.blueprints_updater.file_store as file_store_module

    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path / "sub" if bare else tmp_path)
    pending_dir = str(tmp_path)
    BlueprintFileStore._pending_dir_syncs.add(pending_dir)
    synced: list[str] = []
    real_fsync_dir = file_store_module._fsync_dir

    def tracking_fsync(directory):
        """Record synced directories for this allocation."""
        synced.append(str(directory))
        return real_fsync_dir(directory)

    monkeypatch.setattr(file_store_module, "_fsync_dir", tracking_fsync)
    try:
        BlueprintFileStore.install(
            "bp.yaml" if bare else "sub/bp.yaml",
            "blueprint:\n  name: Rel\n",
            max_backups=1,
            create_backup=False,
            precondition=FileRevisionPrecondition.missing(),
        )
        assert (tmp_path / "sub" / "bp.yaml").exists()
        assert pending_dir in synced
        assert pending_dir not in BlueprintFileStore._pending_dir_syncs
    finally:
        BlueprintFileStore._pending_dir_syncs.discard(pending_dir)


def test_install_claim_rename_failure_preserves_revision_mismatch(
    tmp_path: Path, monkeypatch
) -> None:
    """A claim rename that never lands is a mismatch, not incomplete rollback."""
    target = tmp_path / "bp.yaml"
    target.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    real_replace = os.replace

    def replace_with_external_delete(source: str, destination: str) -> None:
        """Delete the target when the claim rename is attempted."""
        if str(destination).endswith(".delete"):
            target.unlink()
            raise FileNotFoundError(str(source))
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace_with_external_delete)
    with pytest.raises(FileRevisionMismatchError, match="deleted after"):
        BlueprintFileStore.install(
            str(target),
            "blueprint:\n  name: New\n",
            max_backups=1,
            create_backup=False,
            precondition=precondition,
        )


def test_hash_file_if_regular_detects_inplace_edit_at_final_check(
    tmp_path: Path, monkeypatch
) -> None:
    """An in-place same-inode edit before the final stat is a mismatch."""
    target = tmp_path / "bp.yaml"
    target.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    real_stat = os.stat
    calls = {"count": 0}

    def stat_with_edit(path, *args, **kwargs):
        """Rewrite the file in place just before the final identity stat."""
        if kwargs.get("follow_symlinks") is False and str(path) == str(target):
            calls["count"] += 1
            if calls["count"] == 2:
                with open(target, "w", encoding="utf-8") as handle:
                    handle.write("blueprint:\n  name: Replaced\n")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_with_edit)
    with pytest.raises(FileRevisionMismatchError, match="changed while being hashed"):
        BlueprintFileStore.hash_file_if_regular(str(target))


def test_hash_and_snapshot_detect_edit_during_read(tmp_path: Path, monkeypatch) -> None:
    """An in-place edit landing during the read mismatches both readers."""
    target = tmp_path / "bp.yaml"
    target.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    real_fstat = os.fstat
    calls = {"count": 0}

    def fstat_with_edit(descriptor):
        """Rewrite in place just before the post-read fstat returns."""
        calls["count"] += 1
        if calls["count"] == 2:
            with open(target, "w", encoding="utf-8") as handle:
                handle.write("blueprint:\n  name: Replaced During Read\n")
        return real_fstat(descriptor)

    monkeypatch.setattr(os, "fstat", fstat_with_edit)
    with pytest.raises(FileRevisionMismatchError, match="changed while being hashed"):
        BlueprintFileStore.hash_file_if_regular(str(target))

    # Restore the original shorter content so the second run also
    # detects a size change even on coarse-mtime filesystems.
    target.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    calls["count"] = 0
    with pytest.raises(FileRevisionMismatchError, match="changed while being read"):
        BlueprintFileStore.read_revision_snapshot(str(target))


def test_hash_and_snapshot_final_stat_failure_mismatch(tmp_path: Path, monkeypatch) -> None:
    """A failing final path stat is a revision mismatch in both readers."""
    target = tmp_path / "bp.yaml"
    target.write_text("blueprint:\n  name: Old\n", encoding="utf-8")
    real_stat = os.stat
    calls = {"count": 0}

    def stat_failing_final(path, *args, **kwargs):
        """Fail only the final follow_symlinks=False stat of the target."""
        if kwargs.get("follow_symlinks") is False and str(path) == str(target):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError(errno.EIO, "io error")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_failing_final)
    with pytest.raises(FileRevisionMismatchError, match="changed while being hashed"):
        BlueprintFileStore.hash_file_if_regular(str(target))

    calls["count"] = 0
    with pytest.raises(FileRevisionMismatchError, match="changed while being read"):
        BlueprintFileStore.read_revision_snapshot(str(target))


def test_install_skips_existing_unreadable_ancestor_sync(tmp_path: Path, monkeypatch) -> None:
    """Pre-existing x-only ancestors are traversed, never opened for sync."""
    parent = tmp_path / "blueprints"
    parent.mkdir()
    target_dir = parent / "automation"
    target_dir.mkdir()
    target = target_dir / "bp.yaml"
    from custom_components.blueprints_updater import file_store

    sync = MagicMock(wraps=file_store._fsync_dir)
    monkeypatch.setattr(file_store, "_fsync_dir", sync)
    parent.chmod(0o111)
    try:
        BlueprintFileStore.install(
            str(target),
            "blueprint:\n  name: New\n",
            max_backups=0,
            create_backup=False,
            precondition=FileRevisionPrecondition.missing(),
        )
    finally:
        parent.chmod(0o755)
    assert target.read_text(encoding="utf-8") == "blueprint:\n  name: New\n"
    assert str(parent) not in [call.args[0] for call in sync.call_args_list]
    assert str(target_dir) in [call.args[0] for call in sync.call_args_list]


def test_restore_same_bytes_replaced_during_rotation(tmp_path: Path, monkeypatch) -> None:
    """A matching digest cannot retire the synced copy of a displaced inode."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    target.write_bytes(b"A")
    backup.write_bytes(b"B")
    rotate = BlueprintFileStore.rotate_backups

    def replace_after_rotation(*args, **kwargs):
        """Publish identical bytes on an independent inode."""
        rotate(*args, **kwargs)
        other = tmp_path / "other"
        other.write_bytes(b"B")
        other.replace(target)

    monkeypatch.setattr(BlueprintFileStore, "rotate_backups", replace_after_rotation)
    with pytest.raises(FileReplacementVerificationError):
        BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    (saved,) = tmp_path.glob(".bp.yaml.*.rev")
    assert saved.read_bytes() == target.read_bytes() == b"B"
    assert not saved.samefile(target)
    assert saved.with_suffix(".plan").exists()
    assert saved.with_suffix(".tmp").exists()
    assert backup.read_bytes() == b"A"
    assert BlueprintFileStore._find_orphaned_claims(str(target))


def test_restore_cleanup_failure_does_not_reselect_backup(tmp_path: Path, monkeypatch) -> None:
    """A cleanup failure after rotation must not undo the restore on retry."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    target.write_bytes(b"A")
    backup.write_bytes(b"B")
    with monkeypatch.context() as fault:
        fault.setattr(BlueprintFileStore, "rotate_backups", MagicMock(side_effect=OSError("stop")))
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    remove = os.remove

    def fail_cleanup(path):
        """Fail only the last sidecar unlink."""
        if str(path).endswith(".plan"):
            raise OSError("cleanup failed")
        remove(path)

    monkeypatch.setattr(os, "remove", fail_cleanup)
    assert BlueprintFileStore.recover_before_restore(str(target))
    assert target.read_bytes() == b"B"
    assert backup.read_bytes() == b"A"


def test_restore_retries_failed_retirement_sync(tmp_path: Path, monkeypatch) -> None:
    """Rotation witnesses survive a failed supersession barrier."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    target.write_bytes(b"A")
    backup.write_bytes(b"B")
    with monkeypatch.context() as fault:
        fault.setattr(BlueprintFileStore, "rotate_backups", MagicMock(side_effect=OSError("stop")))
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)

    def fail_retirement(directory):
        """Fail only after the claim is renamed."""
        if list(tmp_path.glob("*.superseded")):
            raise OSError("sync failed")
        return _fsync_dir(directory)

    with monkeypatch.context() as fault:
        fault.setattr("custom_components.blueprints_updater.file_store._fsync_dir", fail_retirement)
        with pytest.raises(OSError, match="Unresolved claims"):
            BlueprintFileStore.recover_before_restore(str(target))
    for suffix in (".tmp", ".rev", ".plan"):
        assert list(tmp_path.glob(f".bp.yaml.*{suffix}"))
    assert BlueprintFileStore.recover_before_restore(str(target))
    assert target.read_bytes() == b"B"
    assert backup.read_bytes() == b"A"


def test_restore_honors_reduced_retention(tmp_path: Path, monkeypatch) -> None:
    """A completed restore removes old slots above the configured limit."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"A")
    (tmp_path / "bp.yaml.bak.1").write_bytes(b"B")
    excess = tmp_path / "bp.yaml.bak.2"
    excess.write_bytes(b"C")
    synced = []

    def record_sync(directory):
        """Record whether the excess slot still existed at each barrier."""
        synced.append(excess.exists())
        return _fsync_dir(directory)

    monkeypatch.setattr("custom_components.blueprints_updater.file_store._fsync_dir", record_sync)
    BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    assert synced[-1] is False
    assert not excess.exists()
    assert (tmp_path / "bp.yaml.bak.1").read_bytes() == b"A"


@pytest.mark.parametrize("replaced", [None, "inode", "in_place"])
def test_recover_interrupted_restore_rotation(tmp_path: Path, monkeypatch, replaced) -> None:
    """Finish a landed restore once, without rotating over a third-party replacement."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    target.write_bytes(b"A")
    backup.write_bytes(b"B")
    with monkeypatch.context() as fault:
        fault.setattr(BlueprintFileStore, "rotate_backups", MagicMock(side_effect=OSError("stop")))
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    assert target.read_bytes() == backup.read_bytes() == b"B"
    (witness,) = tmp_path.glob(".bp.yaml.*.tmp")
    assert witness.samefile(target)
    if replaced:
        if replaced == "inode":
            target.unlink()
        target.write_bytes(b"C")
    else:
        with monkeypatch.context() as fault:
            fault.setattr(BlueprintFileStore, "rotate_backups", MagicMock())
            assert BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path)) == 0
        assert witness.exists()
        assert BlueprintFileStore._find_orphaned_claims(str(target))
    BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert target.read_bytes() == (b"C" if replaced else b"B")
    assert backup.read_bytes() == (b"B" if replaced else b"A")
    assert not witness.exists()
    assert not list(tmp_path.glob("*.plan"))
    assert not BlueprintFileStore._find_orphaned_claims(str(target))
    assert BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path)) == 0


@pytest.mark.parametrize("failed_slot", [1, 2, 3])
@pytest.mark.parametrize("after_link", [False, True])
@pytest.mark.parametrize("history", [b"ABCD", b"AACD"])
def test_restore_resumes_partial_shift(
    tmp_path: Path, monkeypatch, failed_slot: int, history: bytes, after_link: bool
) -> None:
    """Each interrupted publication must converge to exactly one rotation."""
    target = tmp_path / "bp.yaml"
    slots = [tmp_path / f"bp.yaml.bak.{n}" for n in range(1, 4)]
    for path, content in zip([target, *slots], history, strict=True):
        path.write_bytes(bytes([content]))
    link = os.link

    def interrupt(source, destination, **kwargs):
        """Stop on either side of publishing the selected slot."""
        if destination == str(slots[failed_slot - 1]):
            if after_link:
                link(source, destination, **kwargs)
            raise OSError("interrupted shift")
        link(source, destination, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, "link", interrupt)
        fault.setattr(os, "pathconf", lambda *_: -1)
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"D", 3, True, restoring=True)
    assert BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path)) == 1
    assert [p.read_bytes() for p in [target, *slots]] == [b"D", b"A", history[1:2], b"C"]


@pytest.mark.parametrize("slot", [1, 3])
def test_restore_preserves_replacement_at_slot_retirement(
    tmp_path: Path, monkeypatch, slot: int
) -> None:
    """A replacement at the last rename survives both shifting and excess pruning."""
    target = tmp_path / "bp.yaml"
    first = tmp_path / "bp.yaml.bak.1"
    victim = tmp_path / f"bp.yaml.bak.{slot}"
    target.write_bytes(b"A")
    if slot != 1:
        first.write_bytes(b"B")
    victim.write_bytes(b"B")
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"edited")
    replace = os.replace

    def race(source, destination):
        """Replace the public slot after the last identity check."""
        if source == str(victim):
            replace(replacement, source)
        replace(source, destination)

    monkeypatch.setattr(os, "replace", race)
    if slot == 1:
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 2, True, restoring=True)
        with pytest.raises(OSError, match="Unresolved claims"):
            BlueprintFileStore.recover_before_restore(str(target))
    else:
        BlueprintFileStore.install(str(target), b"B", 2, True, restoring=True)
    assert target.read_bytes() == b"B"
    assert victim.read_bytes() == b"edited"
    assert (tmp_path / "bp.yaml.bak.2").read_bytes() == b"B"


@pytest.mark.parametrize("edit", [False, True])
def test_restore_replays_claimed_shift(tmp_path: Path, monkeypatch, edit: bool) -> None:
    """An interrupted shift stays discoverable even if the active file changes."""
    target = tmp_path / "bp.yaml"
    first = tmp_path / "bp.yaml.bak.1"
    target.write_bytes(b"A")
    first.write_bytes(b"B")
    replace = os.replace

    def interrupt(source, destination):
        """Stop after the source rename, before verifying the claim."""
        if source == str(first):
            if edit:
                first.unlink()
                first.write_bytes(b"edited")
            replace(source, destination)
            raise OSError("interrupted")
        replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 2, True, restoring=True)
    assert not first.exists()
    if edit:
        target.write_bytes(b"external")
    assert BlueprintFileStore.recover_before_restore(str(target)) is not edit
    assert first.read_bytes() == (b"edited" if edit else b"A")
    assert (tmp_path / "bp.yaml.bak.2").read_bytes() == b"B"
    assert not list(tmp_path.glob("*.s1"))
    assert not BlueprintFileStore.recover_before_restore(str(target))


def test_restore_at_staging_name_limit_replays(tmp_path: Path, monkeypatch) -> None:
    """The longest stageable name also fits all restore sidecars during replay."""
    limit = os.pathconf(tmp_path, "PC_NAME_MAX")
    target = tmp_path / ("x" * (limit - len("..abcdefgh.tmp.yaml")) + ".yaml")
    backup = target.with_name(target.name + ".bak.1")
    target.write_bytes(b"A")
    backup.write_bytes(b"B")
    with monkeypatch.context() as fault:
        fault.setattr(BlueprintFileStore, "_discard_planned_backup", MagicMock(side_effect=OSError))
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    assert BlueprintFileStore.recover_before_restore(str(target))
    assert target.read_bytes() == b"B"
    assert backup.read_bytes() == b"A"


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("interrupt", [False, True])
def test_restore_prunes_at_name_limit(tmp_path: Path, monkeypatch, linked, interrupt) -> None:
    """Compact excess claims fit beside the longest plan and recover the exact slot."""
    limit = os.pathconf(tmp_path, "PC_NAME_MAX")
    target = tmp_path / ("x" * (limit - 14 - len("é.yaml".encode())) + "é.yaml")
    target.write_bytes(b"A")
    Path(f"{target}.bak.1").write_bytes(b"B")
    excess = Path(f"{target}.bak.002")
    if linked:
        excess.symlink_to(target.name)
    else:
        excess.write_bytes(b"C")
    discard = BlueprintFileStore._discard_planned_backup

    def interrupt_prune(path, claim, expected):
        """Leave only the claimed slot behind to simulate interruption."""
        if path == str(excess):
            raise OSError("interrupted")
        discard(path, claim, expected)

    if interrupt:
        monkeypatch.setattr(BlueprintFileStore, "_discard_planned_backup", interrupt_prune)
    BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    assert not os.path.lexists(excess)
    assert BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path)) == int(interrupt)
    if interrupt:
        if linked:
            assert os.readlink(excess) == target.name
        else:
            assert excess.read_bytes() == b"C"


def test_install_detects_same_bytes_replacement_at_cleanup(tmp_path: Path, monkeypatch) -> None:
    """The final staging unlink can race an editor even on an ordinary install."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"A")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"B")
    remove = os.remove

    def replace_at_cleanup(path):
        """Replace the active inode when its staging link is removed."""
        if str(path).endswith(".tmp") and target.samefile(path):
            replacement.replace(target)
        remove(path)

    monkeypatch.setattr(os, "remove", replace_at_cleanup)
    with pytest.raises(FileReplacementVerificationError):
        BlueprintFileStore.install(str(target), b"B", 0, False, reviewed)
    assert not replacement.exists()
    assert target.read_bytes() == b"B"


@pytest.mark.parametrize("suffix", [".rev", ".plan", ".tmp"])
def test_restore_verifies_after_cleanup(tmp_path: Path, monkeypatch, suffix) -> None:
    """An edit at the last unlink cannot return a verified digest or lose restored bytes."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"A")
    backup = tmp_path / "bp.yaml.bak.1"
    backup.write_bytes(b"B")
    remove = os.remove
    plans: list[bytes] = []

    def edit_at_cleanup(path):
        """Edit through the installed inode once the backup has rotated."""
        if str(path).endswith(".plan"):
            plans.append(Path(path).read_bytes())
        # Rotation also unlinks a .tmp, but only the staging link names the active inode.
        selected = str(path).endswith(suffix) and (suffix != ".tmp" or target.samefile(path))
        remove(path)
        if selected and backup.exists() and backup.read_bytes() == b"A":
            target.write_bytes(b"C")

    monkeypatch.setattr(os, "remove", edit_at_cleanup)
    with pytest.raises(FileReplacementVerificationError):
        BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    assert target.read_bytes() == b"C"
    assert backup.read_bytes() == b"A"
    (saved,) = tmp_path.glob("*.rev")
    assert saved.read_bytes() == b"B"
    assert plans == [saved.with_suffix(".plan").read_bytes()]


def test_restore_detects_edit_during_excess_pruning(tmp_path: Path, monkeypatch) -> None:
    """Pruning is another opportunity for a writer to replace the verified target."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"A")
    (tmp_path / "bp.yaml.bak.1").write_bytes(b"B")
    stale = tmp_path / "bp.yaml.bak.2"
    stale.write_bytes(b"C")
    replace = os.replace

    def race(source, destination):
        """Edit the active file as the excess slot is claimed."""
        if source == str(stale):
            target.write_bytes(b"edited")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", race)
    with pytest.raises(FileReplacementVerificationError):
        BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    assert target.read_bytes() == b"edited"
    assert next(tmp_path.glob("*.rev")).read_bytes() == b"B"


@pytest.mark.parametrize("suffix", [".r1", ".rev"])
def test_restore_unknown_presence_preserves_plan(tmp_path: Path, monkeypatch, suffix) -> None:
    """An inspection outage during cleanup cannot prove sidecars redundant."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"A")
    backup = tmp_path / "bp.yaml.bak.1"
    backup.write_bytes(b"B")
    real_stat = os.stat
    real_lstat = os.lstat
    remove = os.remove
    failed = False

    def fail_cleanup(path):
        """Fail rotation or the final independent copy removal."""
        nonlocal failed
        if str(path).endswith(".drop" if suffix == ".r1" else ".rev"):
            failed = True
            raise OSError("interrupted")
        remove(path)

    def inspect(path, *args, **kwargs):
        """Make both lexists and non-following stat unable to inspect the path."""
        if failed and str(path).endswith(suffix):
            raise PermissionError("denied")
        return real_stat(path, *args, **kwargs)

    def inspect_link(path, *args, **kwargs):
        """Simulate the same outage for lstat."""
        if failed and str(path).endswith(suffix):
            raise PermissionError("denied")
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, "remove", fail_cleanup)
        fault.setattr(os, "stat", inspect)
        fault.setattr(os, "lstat", inspect_link)
        if suffix == ".r1":
            with pytest.raises(FileReplacementVerificationError):
                BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
        else:
            result = BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
            assert result.content_hash == BlueprintFileStore._hash_file(str(target))
    (plan,) = tmp_path.glob("*.plan")
    assert plan.with_suffix(suffix).exists()
    if suffix == ".r1":
        assert plan.with_suffix(".tmp").samefile(target)
        assert BlueprintFileStore.recover_before_restore(str(target))
    assert backup.read_bytes() == b"A"


@pytest.mark.parametrize("limit", [1, 2])
def test_restore_probes_existing_shift_links(tmp_path: Path, monkeypatch, limit: int) -> None:
    """Slot-specific link restrictions must fail before the active commit."""
    target = tmp_path / "bp.yaml"
    first = tmp_path / "bp.yaml.bak.1"
    target.write_bytes(b"A")
    first.write_bytes(b"B")
    link = os.link

    def restricted(source, destination, **kwargs):
        """Allow linking staged files but restrict links to the existing inode."""
        info = os.lstat(source)
        if os.path.samestat(info, first.stat()) and info.st_nlink >= limit:
            raise OSError(errno.EMLINK, "link limit")
        link(source, destination, **kwargs)

    monkeypatch.setattr(os, "link", restricted)
    with pytest.raises(OSError, match="link limit"):
        BlueprintFileStore.install(str(target), b"B", 2, True, restoring=True)
    assert target.read_bytes() == b"A"
    assert first.read_bytes() == b"B"
    assert set(tmp_path.iterdir()) == {target, first}


@pytest.mark.parametrize("race", ["scan", "link", "replay"])
def test_restore_shift_rechecks_planned_inode(tmp_path: Path, monkeypatch, race) -> None:
    """Replacing a slot after layout verification cannot authorize its removal."""
    target = tmp_path / "bp.yaml"
    first = tmp_path / "bp.yaml.bak.1"
    second = tmp_path / "bp.yaml.bak.2"
    replacement = tmp_path / "replacement"
    target.write_bytes(b"A")
    first.write_bytes(b"B")
    replacement.write_bytes(b"edited")
    layout = BlueprintFileStore._backup_layout(str(target), 2)
    if race == "replay":
        os.link(first, second)
    scan = BlueprintFileStore._backup_layout
    scans = 0
    link = os.link

    def replace_at_link(source, destination, **kwargs):
        """Swap the source at the syscall boundary, after any preflight check."""
        if race == "link" and source == str(first):
            replacement.replace(first)
        link(source, destination, **kwargs)

    def replace_after_scan(*args):
        """Swap both names together so same-inode checks alone would pass."""
        nonlocal scans
        current = scan(*args)
        scans += 1
        if scans == 2 and race != "link":
            replacement.replace(first)
            if race == "replay":
                second.unlink()
                os.link(first, second)
        return current

    monkeypatch.setattr(BlueprintFileStore, "_backup_layout", replace_after_scan)
    monkeypatch.setattr(os, "link", replace_at_link)
    with pytest.raises(OSError, match="Backup changed during restore shift"):
        BlueprintFileStore.rotate_backups(str(target), 2, original_layout=layout)
    assert first.read_bytes() == b"edited"
    assert second.exists() == (race == "replay")


@pytest.mark.parametrize("scenario", ["replay", "displaced", "edited", "missing"])
@pytest.mark.parametrize("barrier", ["file", "directory"])
def test_restore_requires_durable_retained_copy(
    tmp_path: Path, monkeypatch, scenario: str, barrier: str
) -> None:
    """A failed barrier on the retained inode must leave recovery retryable."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    target.write_bytes(b"A")
    backup.write_bytes(b"B")
    with monkeypatch.context() as fault:
        fault.setattr(BlueprintFileStore, "rotate_backups", MagicMock(side_effect=OSError))
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    (saved,) = tmp_path.glob("*.rev")
    witness = saved.with_suffix(".tmp")
    if scenario == "edited":
        target.write_bytes(b"C")
    if scenario != "replay":
        target.unlink()
        if scenario == "missing":
            backup.unlink()
        else:
            target.write_bytes(b"D")
    retained = saved.with_suffix(".edit") if scenario == "edited" else saved
    fsync = os.fsync
    synced = failed = False

    def fail_barrier(fd):
        """Fail on the retained file or the directory sync immediately after it."""
        nonlocal synced, failed
        info = os.fstat(fd)
        if retained.exists() and os.path.samestat(info, retained.stat()):
            synced = True
        if synced and (barrier == "file" or os.path.samestat(info, tmp_path.stat())):
            failed = True
            raise OSError("sync failed")
        fsync(fd)

    with monkeypatch.context() as fault:
        fault.setattr(os, "fsync", fail_barrier)
        BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert failed
    assert witness.read_bytes() == (b"C" if scenario == "edited" else b"B")
    assert saved.with_suffix(".r1").read_bytes() == b"A"
    if scenario == "missing":
        assert target.samefile(saved.with_suffix(".r1"))
        relinked = target.stat()
        BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
        assert os.path.samestat(target.stat(), relinked)
        assert saved.read_bytes() == b"B"
        assert not witness.exists()
        assert not saved.with_suffix(".plan").exists()
        assert not BlueprintFileStore._find_orphaned_claims(str(target))
    else:
        assert backup.read_bytes() == b"B"


@pytest.mark.parametrize("edit", ["replace", "in_place", "both"])
def test_restore_preserves_displaced_witness(tmp_path: Path, monkeypatch, edit: str) -> None:
    """An editor replacing the active file must not lose the consumed backup."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"A")
    backup = tmp_path / "bp.yaml.bak.1"
    backup.write_bytes(b"B")
    link = os.link

    def interrupt(source, destination):
        """Interrupt rotation after unlinking the selected backup."""
        if destination == str(backup):
            raise OSError("stop")
        link(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(os, "link", interrupt)
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    assert not backup.exists()
    if edit == "replace":
        target.unlink()
    target.write_bytes(b"C")
    if edit == "both":
        target.unlink()
        target.write_bytes(b"D")
        backup.write_bytes(b"C")
    real_open = os.open
    denied = False

    def unreadable_slot(path, flags, *args, **kwargs):
        """A numbered backup may become unreadable before recovery."""
        nonlocal denied
        if path == str(backup):
            denied = True
            raise PermissionError
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", unreadable_slot)
    BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert target.read_bytes() == (b"D" if edit == "both" else b"C")
    if edit == "both":
        assert denied
        (edited,) = tmp_path.glob("*.edit")
        assert edited.read_bytes() == b"C"
    (saved,) = tmp_path.glob("*.rev")
    assert saved.read_bytes() == b"B"
    assert not BlueprintFileStore._find_orphaned_claims(str(target))


@pytest.mark.parametrize("missing", [False, True])
def test_superseded_restore_preserves_discard(tmp_path: Path, monkeypatch, missing) -> None:
    """An occupied slot keeps the discard discoverable until it can be relinked."""
    target = tmp_path / "bp.yaml"
    oldest = tmp_path / "bp.yaml.bak.2"
    target.write_bytes(b"A")
    oldest.write_bytes(b"B")
    with monkeypatch.context() as fault:
        fault.setattr(BlueprintFileStore, "_discard_planned_backup", MagicMock(side_effect=OSError))
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 2, True, restoring=True)
    (discard,) = tmp_path.glob("*.drop")
    discard.write_bytes(b"edited")
    target.unlink()
    if not missing:
        target.write_bytes(b"new")
    oldest.write_bytes(b"occupied")
    BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert oldest.read_bytes() == b"occupied"
    assert discard.read_bytes() == b"edited"
    assert discard.with_suffix(".plan").exists()
    assert BlueprintFileStore._find_orphaned_claims(str(target))
    oldest.unlink()
    BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert target.read_bytes() == (b"A" if missing else b"new")
    assert oldest.read_bytes() == b"edited"
    assert not discard.exists()
    assert not discard.with_suffix(".plan").exists()


@pytest.mark.parametrize("edited", [False, True])
def test_restore_replays_plan_owned_discard(tmp_path: Path, monkeypatch, edited: bool) -> None:
    """A crash after claiming a sparse oldest slot must not resurrect it."""
    limit = os.pathconf(tmp_path, "PC_NAME_MAX")
    target = tmp_path / ("b" * (limit - 20) + ".yaml")
    oldest = Path(f"{target}.bak.2")
    target.write_bytes(b"A")
    oldest.write_bytes(b"B")
    with monkeypatch.context() as fault:
        fault.setattr(BlueprintFileStore, "_discard_planned_backup", MagicMock(side_effect=OSError))
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 2, True, restoring=True)
    (claim,) = tmp_path.glob("*.drop")
    assert claim.read_bytes() == b"B"
    if edited:
        claim.write_bytes(b"D")
    BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert target.read_bytes() == b"B"
    if edited:
        assert oldest.read_bytes() == b"D"
        assert BlueprintFileStore._find_orphaned_claims(str(target))
    else:
        assert not oldest.exists()
        assert Path(f"{target}.bak.1").read_bytes() == b"A"
        assert not BlueprintFileStore._find_orphaned_claims(str(target))


@pytest.mark.parametrize("during_staging", [False, True, "after_scan"])
def test_restore_replay_preserves_edited_oldest_slot(
    tmp_path: Path, monkeypatch, during_staging: bool | str
) -> None:
    """An in-place edit after interruption invalidates the saved rotation plan."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    oldest = tmp_path / "bp.yaml.bak.2"
    target.write_bytes(b"A")
    backup.write_bytes(b"B")
    oldest.write_bytes(b"C")
    with monkeypatch.context() as fault:
        fault.setattr(BlueprintFileStore, "rotate_backups", MagicMock(side_effect=OSError("stop")))
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 2, True, restoring=True)
    hook = None
    if during_staging == "after_scan":
        claim = BlueprintFileStore._claim_revision

        def replace_after_scan(path, destination):
            """Swap the oldest slot between validation and discard."""
            assert path == str(oldest)
            oldest.unlink()
            oldest.write_bytes(b"D")
            claim(path, destination)

        hook = MagicMock(side_effect=replace_after_scan)
        monkeypatch.setattr(BlueprintFileStore, "_claim_revision", hook)
    elif during_staging:
        copy = shutil.copy2

        def edit_oldest(source, destination):
            """Edit after the initial layout check, before the rotation."""
            result = copy(source, destination)
            oldest.write_bytes(b"D")
            return result

        monkeypatch.setattr(shutil, "copy2", edit_oldest)
    else:
        oldest.write_bytes(b"D")
    BlueprintFileStore.recover_orphaned_claims([str(target)])
    if hook is not None:
        hook.assert_called_once()
    assert oldest.read_bytes() == b"D"
    assert target.read_bytes() == backup.read_bytes() == b"B"
    assert BlueprintFileStore._find_orphaned_claims(str(target))


@pytest.mark.parametrize("race", ["claim", "first", "second"])
def test_restore_replay_rejects_concurrent_edits(tmp_path: Path, monkeypatch, race: str) -> None:
    """A stale claim or occupied destination must stop replay without clobbering edits."""
    target = tmp_path / "bp.yaml"
    first = tmp_path / "bp.yaml.bak.1"
    second = tmp_path / "bp.yaml.bak.2"
    target.write_bytes(b"A")
    first.write_bytes(b"B")
    second.write_bytes(b"C")
    with monkeypatch.context() as fault:
        fault.setattr(BlueprintFileStore, "rotate_backups", MagicMock(side_effect=OSError("stop")))
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 2, True, restoring=True)
    copy = shutil.copy2
    link = os.link

    def edit_claim(source, destination):
        """Change the claimed inode before staging its bytes."""
        Path(source).write_bytes(b"edited")
        return copy(source, destination)

    def occupy(source, destination, **kwargs):
        """Claim the vacant slot after layout validation."""
        if Path(destination) == (first if race == "first" else second):
            with open(destination, "xb") as stream:
                stream.write(b"edited")
        link(source, destination, **kwargs)

    if race == "claim":
        monkeypatch.setattr(shutil, "copy2", edit_claim)
    else:
        monkeypatch.setattr(os, "link", occupy)
    BlueprintFileStore.recover_orphaned_claims([str(target)])
    assert target.read_bytes() == b"B"
    assert first.read_bytes() == (b"edited" if race == "first" else b"B")
    assert second.read_bytes() == {"claim": b"C", "first": b"B", "second": b"edited"}[race]
    assert BlueprintFileStore._find_orphaned_claims(str(target))


def test_rejected_restore_replay_preserves_extra_slots(tmp_path: Path, monkeypatch) -> None:
    """A changed layout must not authorize pruning a newly added backup."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    extra = tmp_path / "bp.yaml.bak.2"
    target.write_bytes(b"A")
    backup.write_bytes(b"B")
    with monkeypatch.context() as fault:
        fault.setattr(BlueprintFileStore, "rotate_backups", MagicMock(side_effect=OSError("stop")))
        with pytest.raises(FileReplacementVerificationError):
            BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    backup.rename(extra)
    backup.write_bytes(b"C")
    BlueprintFileStore.recover_orphaned_claims([str(target)])
    assert backup.read_bytes() == b"C"
    assert extra.read_bytes() == b"B"
    assert BlueprintFileStore._find_orphaned_claims(str(target))


def test_reviewed_missing_directory_requires_sync(tmp_path: Path, monkeypatch) -> None:
    """A reviewed retry syncs the surviving ancestor, unlike an ordinary no-op."""
    path = str(tmp_path / "missing" / "bp.yaml")
    sync = MagicMock(side_effect=OSError("sync failed"))
    monkeypatch.setattr(
        "custom_components.blueprints_updater.file_store._sync_required_directory", sync
    )
    missing = FileRevisionPrecondition.missing()
    assert BlueprintFileStore.remove_blueprint_and_backups(path)
    assert BlueprintFileStore.remove_blueprint_and_backups(path, remove_backups=False)
    sync.assert_not_called()
    assert not BlueprintFileStore.remove_blueprint_and_backups(path, missing, False)
    sync.assert_called_once_with(str(tmp_path))
    sync.reset_mock()
    assert not BlueprintFileStore.remove_blueprint_and_backups(path, missing)
    sync.assert_called_once_with(str(tmp_path))


def test_confirm_deletion_rechecks_missing_parent(tmp_path: Path, monkeypatch) -> None:
    """Recreation during namespace checks invalidates the ancestor barrier."""
    target = tmp_path / "missing" / "bp.yaml"

    def recreate(_path):
        """Recreate the parent and file during the last scan."""
        target.parent.mkdir()
        target.write_bytes(b"new")
        return False

    monkeypatch.setattr(BlueprintFileStore, "_backup_namespace_remaining", recreate)
    assert not BlueprintFileStore.confirm_deletion(str(target))
    assert target.read_bytes() == b"new"


def test_restore_rollback_retires_sidecars(tmp_path: Path, monkeypatch) -> None:
    """A failed relink retains both sidecars until the rollback succeeds."""
    target = tmp_path / "bp.yaml"
    claim = tmp_path / ".bp.yaml.abcdefgh.r1"
    plan = claim.with_suffix(".plan")
    witness = claim.with_suffix(".tmp")
    claim.write_bytes(b"A")
    plan.write_bytes(b"plan")
    witness.write_bytes(b"B")
    (tmp_path / "bp.yaml.bak.1").write_bytes(b"B")
    with monkeypatch.context() as fault:
        fault.setattr(os, "link", MagicMock(side_effect=OSError("stop")))
        BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert claim.exists()
    assert plan.exists()
    assert witness.exists()
    BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path))
    assert target.read_bytes() == b"A"
    assert not any(p.exists() for p in (claim, plan, witness))


def test_restore_syncs_plan_before_claim(tmp_path: Path, monkeypatch) -> None:
    """A failed plan barrier must not mutate the active file or backup."""
    target = tmp_path / "bp.yaml"
    backup = tmp_path / "bp.yaml.bak.1"
    target.write_bytes(b"A")
    backup.write_bytes(b"B")

    def fail_plan_sync(directory):
        """A plan visible before the claim rename must receive a barrier."""
        if list(tmp_path.glob("*.plan")) and target.read_bytes() == b"A":
            raise OSError("plan sync failed")
        return _fsync_dir(directory)

    monkeypatch.setattr(
        "custom_components.blueprints_updater.file_store._fsync_dir", fail_plan_sync
    )
    with pytest.raises(OSError, match="plan sync failed"):
        BlueprintFileStore.install(str(target), b"B", 1, True, restoring=True)
    assert target.read_bytes() == b"A"
    assert backup.read_bytes() == b"B"
    assert not list(tmp_path.glob("*.plan"))


def test_install_rejects_same_content_replacement(tmp_path: Path, monkeypatch) -> None:
    """Equal bytes on an unsynced replacement do not prove a durable install."""
    target = tmp_path / "bp.yaml"
    replacement = tmp_path / "edited"
    replacement.write_bytes(b"A")

    def replace_after_sync(directory):
        """Replace the active link between the directory barrier and verification."""
        synced = _fsync_dir(directory)
        if target.exists():
            replacement.replace(target)
        return synced

    monkeypatch.setattr(
        "custom_components.blueprints_updater.file_store._fsync_dir", replace_after_sync
    )
    with pytest.raises(FileReplacementVerificationError):
        BlueprintFileStore.install(str(target), b"A", 0, False)
    assert target.read_bytes() == b"A"


def test_rotate_backups_retries_sync_without_reshifting(tmp_path: Path, monkeypatch) -> None:
    """A landed rotation whose sync failed is not rotated again on retry."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev-B\n", encoding="utf-8")
    (tmp_path / "bp.yaml.bak.1").write_text("rev-A\n", encoding="utf-8")
    import custom_components.blueprints_updater.file_store as file_store_module

    real_fsync_dir = file_store_module._fsync_dir
    syncs = 0

    def fail_first_sync(directory: str) -> os.stat_result | None:
        """Fail after the rotation lands and confirm the next sync is real."""
        nonlocal syncs
        syncs += 1
        assert directory == str(tmp_path)
        assert (tmp_path / "bp.yaml.bak.1").read_text(encoding="utf-8") == "rev-B\n"
        if syncs == 1:
            raise OSError("directory sync failed")
        return real_fsync_dir(directory)

    monkeypatch.setattr(file_store_module, "_fsync_dir", fail_first_sync)
    with pytest.raises(OSError, match="directory sync failed"):
        BlueprintFileStore.rotate_backups(str(target), max_backups=3)
    with monkeypatch.context() as fault:
        fault.setattr(file_store_module, "_fsync_dir", lambda _: None)
        with pytest.raises(OSError, match="sync not confirmed"):
            BlueprintFileStore.rotate_backups(str(target), max_backups=3)
    BlueprintFileStore.rotate_backups(str(target), max_backups=3)
    assert syncs == 2
    # Newest backup already matches the active revision: no shift, no dup.
    assert (tmp_path / "bp.yaml.bak.1").read_text(encoding="utf-8") == "rev-B\n"
    assert (tmp_path / "bp.yaml.bak.2").read_text(encoding="utf-8") == "rev-A\n"
    assert not (tmp_path / "bp.yaml.bak.3").exists()


def test_install_confirms_replaced_backup_after_rotation(tmp_path: Path, monkeypatch) -> None:
    """A byte-identical replacement must be synced before claiming the active file."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    backup = tmp_path / "bp.yaml.bak.1"
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"reviewed")
    unsynced = replacement.stat()
    rotate = BlueprintFileStore.rotate_backups
    fsync = os.fsync

    def replace_after_rotation(path, limit):
        """Swap in a new inode after the original backup was synced."""
        rotate(path, limit)
        replacement.replace(backup)

    def fail_replacement_sync(fd):
        """Reject only the replacement inode's durability barrier."""
        if os.path.samestat(os.fstat(fd), unsynced):
            raise OSError("sync failed")
        fsync(fd)

    monkeypatch.setattr(BlueprintFileStore, "rotate_backups", replace_after_rotation)
    monkeypatch.setattr(os, "fsync", fail_replacement_sync)
    with pytest.raises(OSError, match="sync failed") as exc_info:
        BlueprintFileStore.install(str(target), "new", 1, True, reviewed)
    assert not isinstance(exc_info.value, FileRevisionMismatchError)
    assert target.read_bytes() == b"reviewed"
    assert os.path.samestat(backup.stat(), unsynced)


def test_install_rejects_rotated_backup_with_other_bytes(tmp_path: Path, monkeypatch) -> None:
    """A digest mismatch in the rotated backup is a revision mismatch."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    backup = tmp_path / "bp.yaml.bak.1"
    rotate = BlueprintFileStore.rotate_backups

    def replace_after_rotation(path, limit):
        """Swap in different bytes after rotation."""
        rotate(path, limit)
        backup.write_bytes(b"intervening")

    monkeypatch.setattr(BlueprintFileStore, "rotate_backups", replace_after_rotation)
    with pytest.raises(FileRevisionMismatchError, match="confirm rotated backup"):
        BlueprintFileStore.install(str(target), "new", 1, True, reviewed)
    assert target.read_bytes() == b"reviewed"


def test_commit_receipt_proves_only_the_worker_install(tmp_path: Path) -> None:
    """A receipt binds one attempt token to the exact committed inode."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    token = "a" * 32
    result = BlueprintFileStore.install(str(target), "new", 1, True, reviewed, commit_token=token)
    installed_stat = target.stat()
    receipt = tmp_path / ".bp.yaml.rcpt"
    assert receipt.is_file()
    assert BlueprintFileStore.confirm_commit_receipt(str(target), token, result.content_hash)
    assert not BlueprintFileStore.confirm_commit_receipt(str(target), "b" * 32, result.content_hash)
    assert not BlueprintFileStore.confirm_commit_receipt(str(target), "é" * 32, result.content_hash)
    # An in-place rewrite of identical bytes is a different file state.
    stat_result = target.stat()
    os.utime(target, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 1))
    assert not BlueprintFileStore.confirm_commit_receipt(str(target), token, result.content_hash)
    # So is a replacement inode carrying the same bytes at the same time.
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"new")
    os.utime(
        replacement,
        ns=(installed_stat.st_atime_ns, installed_stat.st_mtime_ns),
    )
    assert replacement.stat().st_ino != installed_stat.st_ino
    replacement.replace(target)
    assert target.stat().st_ino != installed_stat.st_ino
    assert target.stat().st_mtime_ns == installed_stat.st_mtime_ns
    assert not BlueprintFileStore.confirm_commit_receipt(str(target), token, result.content_hash)
    assert BlueprintFileStore.discard_commit_receipt(str(target))
    assert not receipt.exists()
    assert not BlueprintFileStore.discard_commit_receipt(str(target))


def test_commit_receipt_rejects_replacement_during_read(tmp_path: Path, monkeypatch) -> None:
    """A replacement landing while the receipt is read must not confirm."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    token = "a" * 32
    result = BlueprintFileStore.install(str(target), "new", 1, True, reviewed, commit_token=token)
    installed_stat = target.stat()
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"new")
    os.utime(replacement, ns=(installed_stat.st_atime_ns, installed_stat.st_mtime_ns))
    real_receipt_path = BlueprintFileStore._commit_receipt_path

    def replace_on_lookup(file_path):
        """Land the replacement after the first stat, during receipt lookup."""
        replacement.replace(target)
        return real_receipt_path(file_path)

    monkeypatch.setattr(BlueprintFileStore, "_commit_receipt_path", staticmethod(replace_on_lookup))
    assert not BlueprintFileStore.confirm_commit_receipt(str(target), token, result.content_hash)


def test_commit_receipt_removed_when_no_commit_lands(tmp_path: Path) -> None:
    """A rejected CAS must not leave a receipt for a later process to trust."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    stale = BlueprintFileStore.capture_precondition(str(target))
    target.write_bytes(b"edited")
    with pytest.raises(FileRevisionMismatchError):
        BlueprintFileStore.install(str(target), "new", 1, True, stale, commit_token="a" * 32)
    assert not (tmp_path / ".bp.yaml.rcpt").exists()


def test_deletion_namespace_state_rechecks_recreated_active(tmp_path: Path, monkeypatch) -> None:
    """A recreation during the namespace scans is not reported absent."""
    target = tmp_path / "bp.yaml"
    real_find = BlueprintFileStore.find_backup_claims
    created = {"done": False}

    def recreate_during_scan(path):
        """Land a recreated blueprint while the namespace is scanned."""
        if not created["done"]:
            created["done"] = True
            target.write_bytes(b"recreated")
        return real_find(path)

    monkeypatch.setattr(
        BlueprintFileStore, "find_backup_claims", staticmethod(recreate_during_scan)
    )
    assert BlueprintFileStore._deletion_namespace_state(str(target)) == "present"
    target.unlink()
    assert BlueprintFileStore._deletion_namespace_state(str(target)) == "absent"


def test_deletion_namespace_state_rechecks_backup_created_mid_probe(
    tmp_path: Path, monkeypatch
) -> None:
    """A backup created after the backup scan is not reported absent."""
    target = tmp_path / "bp.yaml"
    real_find = BlueprintFileStore.find_backup_claims
    created = {"done": False}

    def create_backup_during_scan(path):
        """Land a numbered backup while the claim namespace is scanned."""
        if not created["done"]:
            created["done"] = True
            (tmp_path / "bp.yaml.bak.1").write_bytes(b"backup")
        return real_find(path)

    monkeypatch.setattr(
        BlueprintFileStore, "find_backup_claims", staticmethod(create_backup_during_scan)
    )
    assert BlueprintFileStore._deletion_namespace_state(str(target)) == "present"


def test_deletion_namespace_state_unknown_when_directory_keeps_changing(
    tmp_path: Path, monkeypatch
) -> None:
    """Persistent namespace churn during the probe cannot confirm absence."""
    target = tmp_path / "bp.yaml"
    real_find = BlueprintFileStore.find_backup_claims

    def churn_during_scan(path):
        """Create and remove an unrelated entry on every probe attempt."""
        stray = tmp_path / "stray.tmp"
        stray.write_bytes(b"x")
        stray.unlink()
        return real_find(path)

    monkeypatch.setattr(BlueprintFileStore, "find_backup_claims", staticmethod(churn_during_scan))
    assert BlueprintFileStore._deletion_namespace_state(str(target)) == "unknown"


@pytest.mark.parametrize(
    ("fail_call", "error"),
    [
        (1, OSError(errno.EIO, "stat failed")),
        (2, OSError(errno.EIO, "stat failed")),
        (1, FileNotFoundError(errno.ENOENT, "gone")),
    ],
)
def test_strict_hash_pathname_stat_failure_classification(
    tmp_path: Path, monkeypatch, fail_call, error
) -> None:
    """Strict hashing propagates stat storage errors, not disappearance."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"new")
    real_stat = os.stat
    calls = {"count": 0}

    def fail_path_stat(path, *args, **kwargs):
        """Fail the selected pathname stat of the hashed file only."""
        if str(path) == str(target) and kwargs.get("follow_symlinks") is False:
            calls["count"] += 1
            if calls["count"] == fail_call:
                raise error
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", fail_path_stat)
    with pytest.raises(
        OSError, match=r"gone|stat failed|File changed while being hashed"
    ) as exc_info:
        BlueprintFileStore._hash_regular_file(
            str(target), sync_if_hash="0" * 64, raise_permission_errors=True
        )
    if isinstance(error, FileNotFoundError):
        assert isinstance(exc_info.value, FileRevisionMismatchError)
    else:
        assert not isinstance(exc_info.value, FileRevisionMismatchError)


@pytest.mark.parametrize("link_target", ["missing", "bp.yaml"])
def test_commit_receipt_symlink_is_invalid_proof(tmp_path: Path, link_target: str) -> None:
    """A receipt symlink is no proof, not a forever-retryable storage error."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    token = "a" * 32
    result = BlueprintFileStore.install(str(target), "new", 1, True, reviewed, commit_token=token)
    receipt = tmp_path / ".bp.yaml.rcpt"
    receipt.unlink()
    receipt.symlink_to(link_target)
    assert not BlueprintFileStore.confirm_commit_receipt(str(target), token, result.content_hash)
    identity, receipt_ok = BlueprintFileStore.confirm_recovered_identity(
        str(target), result.content_hash, token
    )
    assert identity is not None
    assert not receipt_ok


def test_install_rotated_backup_permission_failure_is_storage_error(
    tmp_path: Path, monkeypatch
) -> None:
    """Transient permission on the rotated backup is not a revision change."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    backup = tmp_path / "bp.yaml.bak.1"
    real_open = os.open
    denied = {"done": False}

    def deny_backup_once(path, *args, **kwargs):
        """Deny the first read of the rotated backup, then allow it."""
        if str(path) == str(backup) and backup.exists() and not denied["done"]:
            denied["done"] = True
            raise PermissionError(errno.EACCES, "backup cannot be read")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_backup_once)
    with pytest.raises(PermissionError, match="backup cannot be read") as exc_info:
        BlueprintFileStore.install(str(target), "new", 1, True, reviewed)
    assert not isinstance(exc_info.value, FileRevisionMismatchError)
    assert denied["done"]
    assert target.read_bytes() == b"reviewed"


def test_confirm_recovered_identity_defers_when_file_changes_during_receipt(
    tmp_path: Path, monkeypatch
) -> None:
    """A replacement during receipt lookup yields no confirmed identity."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    token = "a" * 32
    result = BlueprintFileStore.install(str(target), "new", 1, True, reviewed, commit_token=token)
    identity, receipt_ok = BlueprintFileStore.confirm_recovered_identity(
        str(target), result.content_hash, token
    )
    assert identity is not None
    assert receipt_ok
    installed_stat = target.stat()
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"new")
    os.utime(replacement, ns=(installed_stat.st_atime_ns, installed_stat.st_mtime_ns))
    real_receipt_path = BlueprintFileStore._commit_receipt_path

    def replace_on_lookup(file_path):
        """Land the replacement during the receipt lookup."""
        replacement.replace(target)
        return real_receipt_path(file_path)

    monkeypatch.setattr(BlueprintFileStore, "_commit_receipt_path", staticmethod(replace_on_lookup))
    assert BlueprintFileStore.confirm_recovered_identity(
        str(target), result.content_hash, token
    ) == (None, False)


def test_confirm_receipt_permission_failure_is_storage_error(tmp_path: Path, monkeypatch) -> None:
    """An unreadable receipt raises instead of reporting no proof."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    token = "a" * 32
    result = BlueprintFileStore.install(str(target), "new", 1, True, reviewed, commit_token=token)
    real_open = os.open

    def deny_receipt(path, *args, **kwargs):
        """Deny reads of the commit receipt only."""
        if str(path).endswith(".rcpt"):
            raise PermissionError(errno.EACCES, "receipt cannot be read")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_receipt)
    with pytest.raises(PermissionError, match="receipt cannot be read"):
        BlueprintFileStore.confirm_commit_receipt(str(target), token, result.content_hash)
    assert BlueprintFileStore.confirm_recovered_identity(
        str(target), result.content_hash, token
    ) == (None, False)


def test_install_rejects_intervening_backup_revision(tmp_path: Path, monkeypatch) -> None:
    """Returning to reviewed bytes cannot legitimize a backup of another revision."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"reviewed")
    reviewed = BlueprintFileStore.capture_precondition(str(target))
    rotate = BlueprintFileStore.rotate_backups

    def rotate_intervening(path, limit):
        """Rotate a temporary edit between the two active revision checks."""
        target.write_bytes(b"intervening")
        rotate(path, limit)
        target.write_bytes(b"reviewed")

    monkeypatch.setattr(BlueprintFileStore, "rotate_backups", rotate_intervening)
    with pytest.raises(FileRevisionMismatchError):
        BlueprintFileStore.install(str(target), "new", 2, True, reviewed)
    assert target.read_bytes() == b"reviewed"
    assert (tmp_path / "bp.yaml.bak.1").read_bytes() == b"intervening"


@pytest.mark.parametrize("displaced_witness", [False, True])
def test_rotate_backups_syncs_identical_newest_backup_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, displaced_witness: bool
) -> None:
    """An identical newest slot is file-synced before it is accepted.

    A digest match cannot tell whether the matching ``.bak.1`` copy was
    ever synced, so accepting it on a directory sync alone could leave
    the backup contents undurable after a crash.
    """
    target = tmp_path / "bp.yaml"
    target.write_text("same\n", encoding="utf-8")
    newest = tmp_path / "bp.yaml.bak.1"
    newest.write_text("same\n", encoding="utf-8")
    synced: list[os.stat_result] = []
    real_fsync = os.fsync

    def tracking_fsync(descriptor: int) -> None:
        """Record the actual synced inode in call order."""
        synced.append(os.fstat(descriptor))
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", tracking_fsync)
    if displaced_witness:
        witness = tmp_path / ".bp.yaml.abcdefgh.tmp"
        witness.write_bytes(b"same\n")
        BlueprintFileStore._preserve_restore_witness(str(target), str(witness), 3)
    else:
        BlueprintFileStore.rotate_backups(str(target), max_backups=3)

    assert os.path.samestat(synced[0], newest.stat())
    assert os.path.samestat(synced[1], tmp_path.stat())
    assert newest.read_text(encoding="utf-8") == "same\n"
    assert not (tmp_path / "bp.yaml.bak.2").exists()


@pytest.mark.parametrize("barrier", ["file", "directory"])
def test_rotate_backups_rejects_slot_replaced_during_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, barrier: str
) -> None:
    """Syncing the old descriptor cannot verify the replacement at the backup path."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"same\n")
    newest = tmp_path / "bp.yaml.bak.1"
    newest.write_bytes(target.read_bytes())
    original = newest.stat() if barrier == "file" else tmp_path.stat()
    real_fsync = os.fsync

    def replace_during_sync(descriptor: int) -> None:
        """Replace the slot while its original inode is still open."""
        if os.path.samestat(os.fstat(descriptor), original):
            replacement = tmp_path / "replacement"
            replacement.write_bytes(target.read_bytes())
            replacement.replace(newest)
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", replace_during_sync)
    with pytest.raises(FileRevisionMismatchError):
        BlueprintFileStore.rotate_backups(str(target), max_backups=3)
    assert newest.read_bytes() == target.read_bytes()
    assert target.read_bytes() == b"same\n"


@pytest.mark.parametrize("replace", [False, True], ids=["in-place", "same-bytes-replacement"])
def test_restore_rejects_changed_landed_backup(tmp_path: Path, monkeypatch, replace) -> None:
    """A backup changed during directory sync cannot retire the original claim."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"prior")
    newest = tmp_path / "bp.yaml.bak.1"
    real_fsync = os.fsync

    def change_during_sync(descriptor: int) -> None:
        """Edit the landed slot or swap in an unsynced copy."""
        if newest.exists() and os.path.samestat(os.fstat(descriptor), tmp_path.stat()):
            if replace:
                replacement = tmp_path / "replacement"
                replacement.write_bytes(b"prior")
                replacement.replace(newest)
            else:
                newest.write_bytes(b"other")
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", change_during_sync)
    with pytest.raises(FileReplacementVerificationError, match="Backup changed during rotation"):
        BlueprintFileStore.install(str(target), b"restored", 1, True, restoring=True)
    assert target.read_bytes() == b"restored"
    assert next(tmp_path.glob(".bp.yaml.*.r1")).read_bytes() == b"prior"


def test_recovery_skips_nonregular_claim(tmp_path: Path) -> None:
    """A symlinked claim is left recoverable, never linked into place."""
    target = tmp_path / "bp.yaml"
    outside = tmp_path / "outside.yaml"
    outside.write_text("outside\n", encoding="utf-8")
    claim = tmp_path / ".bp.yaml.deadbeef.delete"
    claim.symlink_to(outside)

    assert BlueprintFileStore._recover_orphaned_claims(str(target)) is False
    assert not target.exists()
    assert claim.is_symlink()


def test_recovery_restores_uppercase_target_and_owned_symlink(tmp_path: Path) -> None:
    """Discovery preserves target case; only owned rollback may relink a symlink."""
    target = tmp_path / "example.YAML"
    claim = tmp_path / ".example.YAML.deadbeef.delete"
    claim.write_bytes(b"blueprint revision")
    assert BlueprintFileStore.recover_discovered_orphaned_claims(str(tmp_path)) == 1
    assert target.read_bytes() == b"blueprint revision"
    assert not claim.exists()

    target.unlink()
    claim.symlink_to("other.yaml")
    assert BlueprintFileStore._restore_claimed_file(str(claim), str(target))
    assert os.readlink(target) == "other.yaml"
    assert not claim.is_symlink()


def test_rotate_backups_replaces_symlinked_newest_backup(tmp_path: Path) -> None:
    """A symlinked ``.bak.1`` is nonmatching: rotation replaces the slot."""
    target = tmp_path / "bp.yaml"
    target.write_text("rev-B\n", encoding="utf-8")
    outside = tmp_path / "outside.yaml"
    outside.write_text("rev-B\n", encoding="utf-8")
    newest = tmp_path / "bp.yaml.bak.1"
    newest.symlink_to(outside)
    (tmp_path / "bp.yaml.bak.2").write_text("rev-A\n", encoding="utf-8")

    BlueprintFileStore.rotate_backups(str(target), max_backups=3)

    assert not newest.is_symlink()
    assert newest.read_text(encoding="utf-8") == "rev-B\n"
    assert (tmp_path / "bp.yaml.bak.2").read_text(encoding="utf-8") == "rev-B\n"
    assert (tmp_path / "bp.yaml.bak.3").read_text(encoding="utf-8") == "rev-A\n"
    assert outside.read_text(encoding="utf-8") == "rev-B\n"


@pytest.mark.parametrize("restoring", [False, True])
def test_rotate_backups_can_shift_unreadable_newest_slot(
    tmp_path: Path, monkeypatch, restoring: bool
) -> None:
    """An unreadable old backup cannot block creation of a verified new backup."""
    target = tmp_path / "bp.yaml"
    target.write_text("new\n", encoding="utf-8")
    newest = tmp_path / "bp.yaml.bak.1"
    newest.write_text("old\n", encoding="utf-8")
    unreadable = newest.stat()
    real_open = os.open

    def unreadable_newest(path, *args, **kwargs):
        """Deny reads of the original inode, including after it moves."""
        if str(path).startswith(f"{target}.bak.") and os.path.samestat(os.lstat(path), unreadable):
            raise PermissionError(errno.EACCES, "backup cannot be read")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", unreadable_newest)
    if restoring:
        oldest = tmp_path / "bp.yaml.bak.2"
        oldest.write_bytes(b"restored")
        BlueprintFileStore.install(str(target), oldest.read_bytes(), 2, True, restoring=True)
        assert target.read_bytes() == b"restored"
    else:
        BlueprintFileStore.rotate_backups(str(target), max_backups=2)

    assert newest.read_text(encoding="utf-8") == "new\n"
    assert (tmp_path / "bp.yaml.bak.2").read_text(encoding="utf-8") == "old\n"


@pytest.mark.parametrize("race", [False, True])
def test_restore_removes_witness_and_plan(tmp_path: Path, monkeypatch, race: bool) -> None:
    """Retirement still unlinks the temporary hard link if another writer removed the plan."""
    target = tmp_path / "bp.yaml"
    target.write_bytes(b"original")
    remove = os.remove
    removed_plan = False

    def remove_plan_first(path):
        """Simulate another cleanup removing the plan before this unlink."""
        nonlocal removed_plan
        if str(path).endswith(".plan"):
            remove(path)
            removed_plan = True
        remove(path)

    if race:
        monkeypatch.setattr(os, "remove", remove_plan_first)
    BlueprintFileStore.install(str(target), b"restored", 1, True, restoring=True)
    assert removed_plan == race
    assert target.stat().st_nlink == 1
    assert not list(tmp_path.glob("*.rev"))
    assert not list(tmp_path.glob("*.plan"))
    assert not list(tmp_path.glob("*.tmp"))


def test_link_claim_into_place_missing_claim_fails_closed(tmp_path: Path) -> None:
    """A claim that cannot be statted is never linked into place."""
    target = tmp_path / "bp.yaml"
    assert (
        BlueprintFileStore._link_claim_into_place(str(tmp_path / "missing.delete"), str(target))
        is False
    )
    assert not target.exists()


def test_remove_never_claims_success_with_directory_backup(tmp_path: Path) -> None:
    """A non-regular ``.bak.<n>`` entry blocks the every-backup-removed claim."""
    target = tmp_path / "bp.yaml"
    target.write_text("main\n", encoding="utf-8")
    (tmp_path / "bp.yaml.bak.1").mkdir()
    (tmp_path / "bp.yaml.bak.2").write_text("backup\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))

    assert BlueprintFileStore.remove_blueprint_and_backups(str(target), precondition, True) is False
    assert (tmp_path / "bp.yaml.bak.1").is_dir()
    assert (tmp_path / "bp.yaml.bak.2").read_bytes() == b"backup\n"


def test_remove_retained_claims_require_backup_hashes(tmp_path: Path) -> None:
    """Retained recovery claims are never silently bypassed without digests."""
    target = tmp_path / "bp.yaml"
    (tmp_path / "bp.yaml.bak.1").write_text("backup\n", encoding="utf-8")
    retained: dict[str, str] = {}

    removed = BlueprintFileStore.remove_blueprint_and_backups(
        str(target),
        FileRevisionPrecondition.missing(),
        True,
        retained_backup_claims=retained,
    )

    assert removed is False
    assert retained == {}
    assert (tmp_path / "bp.yaml.bak.1").read_text(encoding="utf-8") == "backup\n"


def test_remove_deletes_version_zero_backup(tmp_path: Path) -> None:
    """Version 0 is in-namespace for deletion, matching claim targets."""
    target = tmp_path / "bp.yaml"
    (tmp_path / "bp.yaml.bak.0").write_text("backup\n", encoding="utf-8")

    assert (
        BlueprintFileStore.remove_blueprint_and_backups(
            str(target), FileRevisionPrecondition.missing(), True
        )
        is True
    )
    assert not (tmp_path / "bp.yaml.bak.0").exists()


def test_hash_file_if_regular_propagates_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Permission failures raise instead of masquerading as absent/non-regular."""
    target = tmp_path / "bp.yaml"
    target.write_text("main\n", encoding="utf-8")
    real_open = os.open

    def deny_fixture(path, *args, **kwargs):
        """Simulate an access error regardless of the test runner's privileges."""
        if path == str(target):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_fixture)
    with pytest.raises(OSError, match="Permission denied") as excinfo:
        BlueprintFileStore.hash_file_if_regular(str(target))
    assert excinfo.value.errno == errno.EACCES


@pytest.mark.parametrize("stem", ["ascii", "ééééé"])
def test_install_long_basename_fails_before_rotating_backups(
    tmp_path: Path, stem: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claim names that exceed NAME_MAX fail before backup history rotates."""
    target = tmp_path / f"{stem}.yaml"
    target.write_text("old\n", encoding="utf-8")
    backup = tmp_path / f"{target.name}.bak.1"
    backup.write_text("older\n", encoding="utf-8")
    precondition = BlueprintFileStore.capture_precondition(str(target))
    monkeypatch.setattr(os, "pathconf", lambda *_args: len(os.fsencode(target.name)) + 9)

    with pytest.raises(OSError, match="too long"):
        BlueprintFileStore.install(str(target), "new\n", 3, True, precondition)

    assert target.read_text(encoding="utf-8") == "old\n"
    assert backup.read_text(encoding="utf-8") == "older\n"
    monkeypatch.setattr(os, "pathconf", lambda *_args: len(os.fsencode(target.name)) + 16)
    BlueprintFileStore.install(str(target), "older\n", 1, True, precondition, restoring=True)
    assert target.read_bytes() == b"older\n"
    assert backup.read_bytes() == b"old\n"
