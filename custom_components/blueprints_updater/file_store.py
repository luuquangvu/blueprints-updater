"""Serialized atomic blueprint filesystem transactions.

Threat model: crash/power loss, cancellation, concurrent cooperating
writers (this integration), and benign non-cooperating writers (editors,
HA Core) are in scope. A malicious same-uid local process is out of scope.
Guarantees: file and directory fsync, hash CAS against the reviewed
revision, and metadata publication only after the committed file verifies
(enforced by callers holding ``transaction``). Preconditioned installs
commit by claiming the current revision aside, re-verifying it, and
linking the new revision into place, so readers may transiently observe
the active path absent during that commit window; a crash inside it
leaves the claimed revision recoverable by startup recovery. No
portable mechanism provides strict CAS, no-clobber rollback, and
old-or-new visibility simultaneously. Verification reads the claimed
inode at check time and claims are re-verified immediately before
unlinking, but a writer that retains an open descriptor to the claimed
inode and writes after that final check cannot be excluded with
portable filesystem APIs; such a writer is outside the guarantee
above (a malicious same-uid writer is out of scope entirely).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import hashlib
import logging
import os
import secrets
import shutil
import stat
import string
import tempfile
import threading
from collections.abc import AsyncGenerator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import ClassVar, Final, Literal
from weakref import WeakValueDictionary

from .const import MAX_BACKUPS
from .exceptions import (
    FileBackupNamespaceConflictError,
    FileClaimRollbackIncompleteError,
    FileDeletionSyncError,
    FileReplacementVerificationError,
    FileRevisionMismatchError,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class FileTransactionResult:
    """Verified result of an install or restore transaction."""

    content_hash: str
    backups_count: int


@dataclass(frozen=True)
class FileRevisionPrecondition:
    """Expected target state for one compare-and-swap filesystem mutation."""

    must_exist: bool
    content_hash: str | None = None

    def __post_init__(self) -> None:
        """Reject contradictory preconditions at construction time."""
        if self.must_exist and self.content_hash is None:
            raise ValueError("An existing-file precondition requires a content hash")
        if not self.must_exist and self.content_hash is not None:
            raise ValueError("A missing-file precondition cannot include a content hash")

    @classmethod
    def existing(cls, content_hash: str) -> FileRevisionPrecondition:
        """Require an existing regular file with the supplied content hash."""
        return cls(must_exist=True, content_hash=content_hash)

    @classmethod
    def missing(cls) -> FileRevisionPrecondition:
        """Require the target path to remain absent until commit."""
        return cls(must_exist=False)


_UNSUPPORTED_FSYNC_ERRNOS: Final = frozenset(
    {errno.EINVAL, errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)}
)
_CLAIM_ALPHABET: Final = string.ascii_letters + string.digits + "_"
_RESTORE_SUFFIXES: Final = {f".r{count}": count for count in range(1, MAX_BACKUPS + 1)}


def _fsync_dir(directory: str) -> os.stat_result | None:
    """Return the synced directory identity, or None if no sync was possible.

    Raises:
        OSError: For genuine I/O failures (including ``EIO``). Only
            documented unsupported-platform errors and a missing
            directory are tolerated: a missing directory has no entries
            left to sync, while a failed sync means the preceding
            mutation must not be reported as durable.
    """
    try:
        descriptor = os.open(directory or ".", os.O_RDONLY)
    except OSError as err:
        if err.errno in _UNSUPPORTED_FSYNC_ERRNOS:
            _LOGGER.debug("Directory fsync unsupported for %s", directory)
            return None
        if err.errno == errno.ENOENT:
            _LOGGER.debug("Directory gone; nothing to fsync for %s", directory)
            return None
        raise
    try:
        os.fsync(descriptor)
        return os.fstat(descriptor)
    except OSError as err:
        if err.errno in _UNSUPPORTED_FSYNC_ERRNOS:
            _LOGGER.debug("Directory fsync unsupported for %s", directory)
            return None
        raise
    finally:
        os.close(descriptor)


def _sync_required_directory(directory: str) -> None:
    """Require a confirmed sync before relying on a newly published name."""
    synced = _fsync_dir(directory)
    if synced is None or not os.path.samestat(synced, os.stat(directory or ".")):
        raise OSError(
            f"Directory sync not confirmed for {directory}; "
            "a stable directory with filesystem support for directory fsync is required"
        )


def _normalize_path_spelling(path: str) -> str:
    """Collapse redundant separators and ``.`` components lexically.

    ``..`` components are preserved verbatim: collapsing them lexically
    could redirect the path when an intermediate component is a symlink.
    The final component is never resolved through a symlink, so spellings
    such as ``bp.yaml.bak.1`` and ``./bp.yaml.bak.1`` compare equal only
    when they lexically denote the same entry under the same directory.
    """
    absolute = path.startswith(os.sep)
    parts = [part for part in path.split(os.sep) if part not in ("", ".")]
    normalized = os.sep.join(parts)
    if absolute:
        return os.sep + normalized if normalized else os.sep
    return normalized or "."


class BlueprintFileStore:
    """Own per-path locking and atomic blueprint file mutations."""

    _path_locks: ClassVar[WeakValueDictionary[str, asyncio.Lock]] = WeakValueDictionary()
    # Containing directories whose created entries still await a sync;
    # retained until the sync succeeds so a later allocation retries it.
    _pending_dir_syncs: ClassVar[set[str]] = set()
    _pending_dir_sync_lock: ClassVar[threading.Lock] = threading.Lock()

    @classmethod
    @asynccontextmanager
    async def transaction(cls, path: str) -> AsyncGenerator[None]:
        """Serialize every mutation of one canonical blueprint path."""
        canonical_path = os.path.realpath(path)
        lock = cls._path_locks.setdefault(canonical_path, asyncio.Lock())
        async with lock:
            yield

    @staticmethod
    def backup_path(file_path: str, version: int | str) -> str:
        """Return the numbered backup path for a blueprint."""
        return f"{file_path}.bak.{version}"

    @staticmethod
    def count_backups(file_path: str, max_backups: int) -> int:
        """Count existing numbered backups up to the configured limit."""
        return sum(
            os.path.isfile(BlueprintFileStore.backup_path(file_path, version))
            for version in range(1, max_backups + 1)
        )

    @staticmethod
    def read_backup(file_path: str, version: int) -> str:
        """Read one backup as strict UTF-8 before any filesystem mutation."""
        with open(BlueprintFileStore.backup_path(file_path, version), encoding="utf-8") as file:
            return file.read()

    @staticmethod
    def _find_backup_files(
        file_path: str, min_version: int = 1, *, strict: bool = False
    ) -> list[tuple[int, str]]:
        """Find all valid numbered backup files for a blueprint, sorted by version number.

        Args:
            file_path: Path to the blueprint file.
            min_version: Minimum version number to include (default 1).
            strict: Raise OSError when a candidate backup cannot be
                inspected instead of silently omitting it. Deletion uses
                strict mode so an uninspectable backup blocks the
                "every backup removed" success claim.

        Returns:
            List of (version_number, backup_file_path) tuples.
        """
        directory = os.path.dirname(file_path) or "."
        prefix = f"{os.path.basename(file_path)}.bak."
        # Scan directly: isdir swallows stat errors, masking failures as empty.
        try:
            scandir_ctx = os.scandir(directory)
        except FileNotFoundError:
            return []

        backups: list[tuple[int, str]] = []
        with scandir_ctx as entries:
            for entry in entries:
                if not entry.name.startswith(prefix):
                    continue
                suffix = entry.name[len(prefix) :]
                if not suffix.isascii() or not suffix.isdecimal():
                    continue
                version = int(suffix)
                if version < min_version:
                    continue
                try:
                    is_file = (strict and entry.is_symlink()) or entry.is_file()
                except OSError as err:
                    if strict:
                        raise OSError(f"Failed to inspect backup {entry.path}: {err}") from err
                    _LOGGER.warning("Failed to inspect stale backup %s: %s", entry.path, err)
                    continue
                if is_file:
                    backups.append((version, entry.path))
                elif strict:
                    # A directory/FIFO in the backup namespace
                    # must block the "every backup removed" success claim
                    # instead of being silently omitted.
                    raise OSError(f"Backup path is not a regular file: {entry.path}")

        return sorted(backups, key=lambda x: x[0])

    @staticmethod
    def _backup_namespace_remaining(file_path: str, *, strict: bool = False) -> bool:
        """Return whether any ``<file>.bak.<n>`` entry remains in the directory.

        Any entry type counts (regular file, directory, FIFO, symlink) and
        version 0 is in-namespace, matching ``find_backup_claims``. An
        uninspectable directory fails closed as remaining.
        """
        directory = os.path.dirname(file_path) or "."
        prefix = f"{os.path.basename(file_path)}.bak."
        try:
            with os.scandir(directory) as entries:
                return any(
                    entry.name.startswith(prefix)
                    and entry.name[len(prefix) :].isascii()
                    and entry.name[len(prefix) :].isdecimal()
                    for entry in entries
                )
        except FileNotFoundError:
            return False
        except OSError as err:
            if strict:
                raise
            _LOGGER.warning("Failed to scan backup namespace for '%s': %s", file_path, err)
            return True

    @staticmethod
    def _path_presence(file_path: str) -> Literal["present", "absent", "unknown"]:
        """Classify a path as confirmed present, confirmed absent, or unknown.

        ``os.path.exists`` reports False for permission and I/O errors, which
        would incorrectly turn an inaccessible blueprint into a deletion
        success. Only ``FileNotFoundError`` proves that the path is gone;
        any other stat error leaves the state unknown.
        """
        try:
            os.stat(file_path, follow_symlinks=False)
        except FileNotFoundError:
            return "absent"
        except OSError:
            return "unknown"
        return "present"

    @staticmethod
    def path_is_absent(file_path: str) -> bool:
        """Return whether a path is provably absent (see ``_path_presence``)."""
        return BlueprintFileStore._path_presence(file_path) == "absent"

    @staticmethod
    def _deletion_namespace_state(
        file_path: str,
    ) -> Literal["present", "absent", "unknown"]:
        """Classify the active path plus its backup and claim namespace.

        An already-missing deletion is only complete when no numbered
        backup or recoverable claim remains either; a new backup appearing
        after the active path was confirmed absent must preserve the
        repair for fresh consent instead of being orphaned.

        The backup and claim scans are separate directory walks, so an
        entry created after its own scan could otherwise be missed while
        the final active-path recheck still reports absent. Directory
        identity (device/inode plus size/mtime/ctime, which change on
        entry create/delete/rename) is compared across the whole probe:
        a change re-runs the probe, and persistent churn reports
        ``unknown`` instead of confirming from inconsistent observations.
        A missing directory is a stable empty namespace.
        """
        directory = os.path.dirname(file_path) or "."

        def directory_identity() -> tuple[int, int, int, int, int] | None:
            try:
                return BlueprintFileStore._file_identity(os.stat(directory))
            except FileNotFoundError:
                return None

        for _attempt in range(3):
            try:
                before = directory_identity()
            except OSError:
                return "unknown"
            presence = BlueprintFileStore._path_presence(file_path)
            if presence != "absent":
                return presence
            try:
                if BlueprintFileStore._backup_namespace_remaining(file_path, strict=True):
                    return "present"
                if BlueprintFileStore.find_backup_claims(file_path):
                    return "present"
                if BlueprintFileStore._find_orphaned_claims(file_path):
                    return "present"
            except OSError:
                return "unknown"
            # Recheck after the scans: the file may have been recreated while
            # its backup and claim namespace was being walked.
            final_presence = BlueprintFileStore._path_presence(file_path)
            if final_presence != "absent":
                return final_presence
            try:
                after = directory_identity()
            except OSError:
                return "unknown"
            if before == after:
                return "absent"
        return "unknown"

    @staticmethod
    def _name_limit(directory: str) -> int:
        """Return the filesystem's component limit in bytes."""
        try:
            limit = os.pathconf(directory, "PC_NAME_MAX")
        except (OSError, ValueError):
            return 255
        return limit if limit >= 0 else 255

    @staticmethod
    def _backup_claim_name(name: str, limit: int) -> str:
        """Omit the redundant 'bak.' when the six-character claim token needs room."""
        if len(os.fsencode(name)) + 10 > limit:
            blueprint, separator, slot = name.rpartition(".bak.")
            if separator and slot.isascii() and slot.isdecimal():
                return f"{blueprint}.{slot}"
        return name

    @staticmethod
    def _claim_format(file_path: str) -> tuple[str, int, str]:
        """Check that a recoverable claim fits before changing backup history."""
        limit = BlueprintFileStore._name_limit(os.path.dirname(file_path) or ".")
        name = BlueprintFileStore._backup_claim_name(os.path.basename(file_path), limit)
        room = limit - len(os.fsencode(name))
        for token_length, suffix in ((8, ".delete"), (6, ".d")):
            if room >= token_length + len(suffix) + 2:
                return name, token_length, suffix
        raise OSError(errno.ENAMETOOLONG, "Blueprint file name too long for claim", file_path)

    @staticmethod
    def _claim_revision_path(file_path: str) -> str:
        """Return an absent sibling path used to atomically claim a deletion.

        The name is minted without creating a placeholder file: an empty
        ``.delete`` file left by a crash would sit inside the recovery
        namespace and could be linked back as a zero-byte blueprint.
        """
        directory = os.path.dirname(file_path) or "."
        name, token_length, suffix = BlueprintFileStore._claim_format(file_path)
        for _attempt in range(100):
            token = "".join(secrets.choice(_CLAIM_ALPHABET) for _char in range(token_length))
            candidate = os.path.join(directory, f".{name}.{token}{suffix}")
            if not os.path.lexists(candidate):
                return candidate
        raise OSError("Could not allocate a unique claim path")

    @staticmethod
    def _discard_claim_guard(claim_path: str) -> bool:
        """Remove only an unused reservation, never a landed file claim."""
        if os.path.islink(claim_path) and os.readlink(claim_path) == os.path.basename(claim_path):
            os.unlink(claim_path)
            return True
        return False

    @staticmethod
    def _claim_revision(file_path: str, claim_path: str) -> None:
        """Reserve a non-directory destination so POSIX rename rejects directories.

        A self-link cannot be mistaken for recoverable file bytes after a crash.
        """
        os.symlink(os.path.basename(claim_path), claim_path)
        try:
            os.replace(file_path, claim_path)
        except OSError as err:
            BlueprintFileStore._discard_claim_guard(claim_path)
            if err.errno in (errno.ENOTDIR, errno.EISDIR):
                raise FileRevisionMismatchError("Blueprint replaced by a directory") from err
            raise

    @staticmethod
    def _ensure_hard_link_support(
        source_path: str, directory: str, *, check_symlink: bool = False
    ) -> None:
        """Verify hard links work in ``directory`` before any claim rename.

        Claim-link commits depend on ``os.link``; on filesystems without
        hard-link support the failure must surface before the active file
        is renamed aside, never after. Raises:
            OSError: If a probe hard link cannot be created and removed.
        """
        descriptor, probe_path = tempfile.mkstemp(
            prefix=".bp-link-probe.", dir=os.path.realpath(directory)
        )
        os.close(descriptor)
        os.remove(probe_path)
        try:
            os.link(source_path, probe_path)
        except OSError as err:
            raise OSError(
                "Hard links are required for atomic blueprint replacement "
                "but are unsupported on this filesystem"
            ) from err
        try:
            os.remove(probe_path)
        except OSError as err:
            _LOGGER.warning("Could not remove hard-link probe '%s': %s", probe_path, err)
            raise
        if check_symlink:
            # Claim reservation requires a self-link after backup rotation.
            os.symlink(os.path.basename(probe_path), probe_path)
            BlueprintFileStore._discard_claim_guard(probe_path)

    @staticmethod
    def _link_claim_into_place(
        claim_path: str, file_path: str, *, owned: bool = False, restore_slots: int | None = None
    ) -> bool:
        """Link a claim back to its active name and retire it, durably.

        Returns True only when the new link was synced before the claim
        was removed. On any failure the claim stays in the recovery
        namespace so a later pass can retry; a sync failure in
        particular must never retire the only durable copy.
        """
        try:
            claim_stat = os.lstat(claim_path)
        except OSError as err:
            _LOGGER.warning(
                "Could not stat claimed blueprint '%s'; leaving it recoverable: %s",
                claim_path,
                err,
            )
            return False
        if not owned and not stat.S_ISREG(claim_stat.st_mode):
            _LOGGER.warning(
                "Claimed blueprint '%s' is not a regular file; leaving it recoverable",
                claim_path,
            )
            return False
        try:
            if owned and stat.S_ISLNK(claim_stat.st_mode):
                os.link(claim_path, file_path, follow_symlinks=False)
            else:
                os.link(claim_path, file_path)
        except FileExistsError:
            _LOGGER.warning(
                "Preserved unexpected blueprint replacement at '%s'; '%s' is occupied",
                claim_path,
                file_path,
            )
            return False
        except OSError as err:
            _LOGGER.warning(
                "Could not atomically restore claimed blueprint from '%s': %s",
                claim_path,
                err,
            )
            return False
        directory = os.path.dirname(file_path) or "."
        try:
            _sync_required_directory(directory)
            if restore_slots:
                # Keep the claim discoverable until the consumed backup is durable.
                witness = os.path.splitext(claim_path)[0] + ".tmp"
                if not BlueprintFileStore.path_is_absent(witness):
                    BlueprintFileStore._preserve_restore_witness(file_path, witness, restore_slots)
            if not os.path.samestat(os.lstat(file_path), claim_stat) or not os.path.samestat(
                os.lstat(claim_path), claim_stat
            ):
                return False
        except OSError as err:
            _LOGGER.warning(
                "Could not confirm restored blueprint '%s' (claim kept): %s", file_path, err
            )
            return False
        try:
            os.remove(claim_path)
        except OSError as err:
            _LOGGER.warning(
                "Restored blueprint '%s' but claim cleanup is pending ('%s'): %s",
                file_path,
                claim_path,
                err,
            )
            return False
        return True

    @staticmethod
    def _restore_claimed_file(claim_path: str, file_path: str) -> bool:
        """Put a claimed file back via hard link, never overwriting a newer file."""
        return BlueprintFileStore._link_claim_into_place(claim_path, file_path, owned=True)

    @staticmethod
    def _parse_claim_target_name(entry_name: str) -> str | None:
        """Parse a regular or compact claim filename exactly.

        Returns the target basename only when the complete name matches
        a claim format produced by ``_claim_revision_path``. A prefix match
        would confuse dot-extended siblings such as ``a.yaml.extra.yaml`` with ``a.yaml``.
        """
        if not entry_name.startswith("."):
            return None
        alphabet = _CLAIM_ALPHABET
        if entry_name.endswith(".l"):
            suffix = ".l"
            token_length = len(entry_name[:-2].rpartition(".")[2])
            if not 6 <= token_length <= 43:
                return None
            alphabet += "-"
        elif entry_name.endswith(".link"):
            suffix, token_length = ".link", 64
        elif entry_name.endswith(".delete"):
            suffix, token_length = ".delete", 8
        elif (suffix := os.path.splitext(entry_name)[1]) in _RESTORE_SUFFIXES:
            token_length = len(entry_name[: -len(suffix)].rpartition(".")[2])
            if token_length not in (7, 8):
                return None
        elif entry_name.endswith(".d"):
            suffix, token_length = ".d", 6
        else:
            return None
        stem = entry_name[1 : -len(suffix)]
        target, separator, random_token = stem.rpartition(".")
        if (
            not separator
            or not target
            or len(random_token) != token_length
            or any(char not in alphabet for char in random_token)
        ):
            return None
        if suffix in _RESTORE_SUFFIXES:
            return target if target.lower().endswith((".yaml", ".yml")) else None
        if suffix in (".d", ".l"):
            base, _, slot = target.rpartition(".")
            if base.lower().endswith((".yaml", ".yml")) and slot.isascii() and slot.isdecimal():
                return f"{base}.bak.{slot}"
        blueprint, backup_separator, suffix = target.rpartition(".bak.")
        if backup_separator and suffix.isascii() and suffix.isdecimal():
            return target if blueprint.lower().endswith((".yaml", ".yml")) else None
        if not entry_name.endswith((".delete", ".d")):
            return None
        return target if target.lower().endswith((".yaml", ".yml")) else None

    @staticmethod
    def _find_orphaned_claims(file_path: str) -> list[str]:
        """Locate ``.delete`` claim siblings left behind for one blueprint."""
        directory = os.path.dirname(file_path) or "."
        target_name = os.path.basename(file_path)
        try:
            with os.scandir(directory) as entries:
                return [
                    entry.path
                    for entry in entries
                    if BlueprintFileStore._parse_claim_target_name(entry.name) == target_name
                ]
        except FileNotFoundError:
            return []
        except OSError as err:
            _LOGGER.warning("Could not scan for orphaned claims in %s: %s", directory, err)
            raise

    @staticmethod
    def _mark_claim_superseded(claim_path: str) -> bool:
        """Rename a superseded claim out of automatic recovery reach.

        The claim bytes stay on disk for inspection under a
        ``.superseded`` name (or a shorter name at the filesystem limit),
        but recovery never resurrects them if the newer active file is later removed.
        """
        try:
            try:
                retired = claim_path + ".superseded"
                os.replace(claim_path, retired)
            except OSError as err:
                if err.errno != errno.ENAMETOOLONG:
                    raise
                stem, suffix = os.path.splitext(claim_path)
                retired = stem + (".old" if suffix == ".delete" else ".o")
                os.replace(claim_path, retired)
        except OSError as err:
            _LOGGER.warning("Could not mark superseded claim '%s': %s", claim_path, err)
            return False
        # Sync the rename itself so a crash cannot resurrect the claim
        # once the newer active file's later deletion is durable.
        try:
            _sync_required_directory(os.path.dirname(claim_path) or ".")
        except OSError as err:
            _LOGGER.warning("Could not sync superseded claim rename '%s': %s", claim_path, err)
            if os.path.splitext(claim_path)[1] in _RESTORE_SUFFIXES:
                # Keep replay discoverable without overwriting a competing name.
                os.link(retired, claim_path)
                os.remove(retired)
            return False
        return True

    @staticmethod
    def _recover_claims_for_target(
        file_path: str, claim_paths: Iterable[str], *, rotation_only: bool = False
    ) -> bool:
        """Recover the given claims for one target; return whether restored.

        A claim sibling (``.<name>.<random>.delete``) holds the only copy
        when a crash or failed restore interrupted a claim-based mutation.
        When the active path is confirmed absent the claim is linked
        back; when a newer active file is confirmed present it always
        wins and the claim is marked superseded so it can never be
        resurrected over a later deletion. An unknown presence (stat
        error) leaves the claim recoverable for a later pass.
        """
        restored = False
        rotated = False
        for claim_path in claim_paths:
            try:
                if BlueprintFileStore._discard_claim_guard(claim_path):
                    continue
            except OSError:
                _LOGGER.warning("Could not check claim reservation %s", claim_path, exc_info=True)
                continue
            presence = BlueprintFileStore._path_presence(file_path)
            # Only numbered backups can carry a link revision. Bind the
            # recovery name to the reviewed link text, never its referent.
            if claim_path.endswith((".link", ".l")):
                try:
                    link = os.lstat(claim_path)
                    target = BlueprintFileStore._parse_claim_target_name(
                        os.path.basename(claim_path)
                    )
                    if target != os.path.basename(
                        file_path
                    ) or not BlueprintFileStore._matches_backup_link_claim(
                        claim_path, "symlink:" + os.readlink(claim_path)
                    ):
                        continue
                    if presence == "absent":
                        restored |= BlueprintFileStore._restore_claimed_file(claim_path, file_path)
                    elif presence == "present":
                        active = os.lstat(file_path)
                        if not (stat.S_ISREG(active.st_mode) or stat.S_ISLNK(active.st_mode)):
                            continue
                        _sync_required_directory(os.path.dirname(file_path) or ".")
                        if os.path.samestat(os.lstat(file_path), active) and os.path.samestat(
                            os.lstat(claim_path), link
                        ):
                            if os.path.samestat(active, link):
                                os.remove(claim_path)
                            else:
                                BlueprintFileStore._mark_claim_superseded(claim_path)
                except OSError:
                    _LOGGER.warning("Could not recover backup link %s", claim_path, exc_info=True)
                continue
            if presence == "present":
                # Only a regular active file supersedes a claim.
                try:
                    active_stat = os.lstat(file_path)
                    claim_stat = os.lstat(claim_path)
                except OSError:
                    _LOGGER.warning(
                        "Could not compare '%s' with claim '%s'; leaving claim recoverable",
                        file_path,
                        claim_path,
                    )
                    continue
                if not stat.S_ISREG(active_stat.st_mode) or not stat.S_ISREG(claim_stat.st_mode):
                    _LOGGER.warning(
                        "Active path '%s' is not a regular file; leaving claim '%s' recoverable",
                        file_path,
                        claim_path,
                    )
                    continue
                # Sync first: an interrupted commit may leave the active link unsynced.
                try:
                    _sync_required_directory(os.path.dirname(file_path) or ".")
                except OSError as err:
                    _LOGGER.warning(
                        "Could not sync directory for '%s'; leaving claim '%s' recoverable: %s",
                        file_path,
                        claim_path,
                        err,
                    )
                    continue
                # Recheck after syncing: only the verified regular files
                # may supersede; a changed/missing path keeps the claim.
                try:
                    active_recheck = os.lstat(file_path)
                    claim_recheck = os.lstat(claim_path)
                except OSError:
                    _LOGGER.warning(
                        "Active path '%s' changed during sync; leaving claim '%s' recoverable",
                        file_path,
                        claim_path,
                    )
                    continue
                if (
                    not stat.S_ISREG(active_recheck.st_mode)
                    or not stat.S_ISREG(claim_recheck.st_mode)
                    or (active_recheck.st_dev, active_recheck.st_ino)
                    != (active_stat.st_dev, active_stat.st_ino)
                    or (claim_recheck.st_dev, claim_recheck.st_ino)
                    != (claim_stat.st_dev, claim_stat.st_ino)
                ):
                    _LOGGER.warning(
                        "Active path '%s' changed during sync; leaving claim '%s' recoverable",
                        file_path,
                        claim_path,
                    )
                    continue
                stem, suffix = os.path.splitext(claim_path)
                if slots := _RESTORE_SUFFIXES.get(suffix):
                    # Only the original temp inode proves our replacement landed.
                    # A competing active file must not consume the selected backup.
                    witness = stem + ".tmp"
                    try:
                        witness_stat = None
                        if not BlueprintFileStore.path_is_absent(witness):
                            witness_stat = os.lstat(witness)
                            if os.path.samestat(active_recheck, witness_stat):
                                if BlueprintFileStore._rotate_restore(
                                    file_path, claim_path, slots, witness_stat
                                ):
                                    # Keep both replay witnesses until the claim is
                                    # retired. A cleanup failure must not make the
                                    # caller select the newly renumbered backup.
                                    if not BlueprintFileStore._mark_claim_superseded(
                                        claim_path
                                    ) or not BlueprintFileStore.path_is_absent(claim_path):
                                        continue
                                    rotated = True
                                    restored = True
                                    os.remove(stem + ".rev")
                                    os.remove(witness)
                                    os.remove(stem + ".plan")
                                    continue
                            elif stat.S_ISREG(witness_stat.st_mode):
                                BlueprintFileStore._preserve_restore_witness(
                                    file_path, witness, slots
                                )
                        BlueprintFileStore._restore_displaced_slots(file_path, stem, slots)
                        if witness_stat is not None and stat.S_ISREG(witness_stat.st_mode):
                            os.remove(witness)
                        with contextlib.suppress(FileNotFoundError):
                            os.remove(stem + ".plan")
                        if os.path.samestat(active_recheck, claim_recheck):
                            # A previous relink landed before preservation finished.
                            if os.path.samestat(os.lstat(file_path), active_recheck) and (
                                os.path.samestat(os.lstat(claim_path), claim_recheck)
                            ):
                                os.remove(claim_path)
                                restored = True
                            continue
                    except OSError:
                        _LOGGER.warning("Could not finish restore for %s", file_path, exc_info=True)
                        continue
                BlueprintFileStore._mark_claim_superseded(claim_path)
                continue
            if presence == "unknown":
                _LOGGER.warning(
                    "Could not determine state of '%s'; leaving claim '%s' recoverable",
                    file_path,
                    claim_path,
                )
                continue
            stem, suffix = os.path.splitext(claim_path)
            if slots := _RESTORE_SUFFIXES.get(suffix):
                try:
                    BlueprintFileStore._restore_displaced_slots(file_path, stem, slots)
                except OSError:
                    _LOGGER.warning("Could not recover discard for %s", file_path, exc_info=True)
                    continue
            if BlueprintFileStore._link_claim_into_place(
                claim_path, file_path, restore_slots=slots
            ):
                restored = True
                if slots:
                    try:
                        with contextlib.suppress(FileNotFoundError):
                            os.remove(stem + ".tmp")
                        with contextlib.suppress(FileNotFoundError):
                            os.remove(stem + ".plan")
                    except OSError:
                        _LOGGER.warning("Could not clean restore for %s", file_path, exc_info=True)
                _LOGGER.warning(
                    "Recovered blueprint '%s' from orphaned claim '%s'", file_path, claim_path
                )
        return rotated if rotation_only else restored

    @staticmethod
    def recover_before_restore(file_path: str) -> bool:
        """Recover rollback claims and report whether a prior restore rotated slots."""
        claims = BlueprintFileStore._find_orphaned_claims(file_path)
        if not claims:
            return False
        rotated = BlueprintFileStore._recover_claims_for_target(
            file_path, claims, rotation_only=True
        )
        if BlueprintFileStore._find_orphaned_claims(file_path):
            raise OSError(f"Unresolved claims before restore of {file_path}")
        return rotated

    @staticmethod
    def _recover_orphaned_claims(file_path: str) -> bool:
        """Restore a claimed blueprint whose active path is absent."""
        return BlueprintFileStore._recover_claims_for_target(
            file_path, BlueprintFileStore._find_orphaned_claims(file_path)
        )

    @staticmethod
    def find_orphaned_claims(
        file_paths: Iterable[str], *, strict: bool = True
    ) -> dict[str, list[str]]:
        """Index orphaned claims, failing closed unless doing best-effort recovery.

        Paths are grouped by directory so each directory is scanned once
        and its claims are matched against the group's target basenames,
        instead of rescanning the directory for every blueprint.
        """
        claimed: dict[str, list[str]] = {}
        groups: dict[str, dict[str, None]] = {}
        for file_path in file_paths:
            directory = os.path.dirname(file_path) or "."
            groups.setdefault(directory, {})[os.path.basename(file_path)] = None
        for directory, target_names in groups.items():
            claims_by_target: dict[str, list[str]] = {name: [] for name in target_names}
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        target_name = BlueprintFileStore._parse_claim_target_name(entry.name)
                        if target_name is not None and target_name in claims_by_target:
                            claims_by_target[target_name].append(entry.path)
            except FileNotFoundError:
                continue
            except OSError as err:
                if strict:
                    raise
                _LOGGER.debug("Could not scan for orphaned claims in %s: %s", directory, err)
                continue
            for target_name, claim_paths in claims_by_target.items():
                if claim_paths:
                    claimed[os.path.join(directory, target_name)] = claim_paths
        return claimed

    @staticmethod
    def recover_orphaned_claims(file_paths: Iterable[str]) -> None:
        """Recover orphaned claims for each given blueprint path."""
        claims = BlueprintFileStore.find_orphaned_claims(file_paths, strict=False)
        for path, claim_paths in claims.items():
            BlueprintFileStore._recover_claims_for_target(path, claim_paths)

    @staticmethod
    def recover_discovered_orphaned_claims(blueprints_root: str) -> int:
        """Recover orphaned claims discovered under the blueprints tree.

        A blueprint claimed before its path was ever persisted (crash in
        the claim window of a first install) has no metadata entry for
        startup recovery to iterate; discovering claim siblings directly
        and deriving their exact targets covers that window. Returns the
        number of blueprint targets recovered.
        """
        claims_by_target: dict[str, list[str]] = {}
        if not os.path.isdir(blueprints_root):
            return 0

        def _on_walk_error(err: OSError) -> None:
            _LOGGER.debug("Could not scan %s for orphaned claims: %s", err.filename, err)

        # Index claims from the single tree walk instead of rescanning
        # each target's directory again.
        for dirpath, dirnames, filenames in os.walk(blueprints_root, onerror=_on_walk_error):
            # os.walk classifies links to existing directories as directories.
            filenames.extend(
                name
                for name in dirnames
                if name.endswith((".link", ".l")) and os.path.islink(os.path.join(dirpath, name))
            )
            for filename in filenames:
                target_name = BlueprintFileStore._parse_claim_target_name(filename)
                if target_name is not None:
                    target_path = os.path.join(dirpath, target_name)
                    claims_by_target.setdefault(target_path, []).append(
                        os.path.join(dirpath, filename)
                    )
        recovered = 0
        for target_path in sorted(claims_by_target):
            if BlueprintFileStore._recover_claims_for_target(
                target_path, claims_by_target[target_path]
            ):
                recovered += 1
        return recovered

    @staticmethod
    def remove_blueprint_and_backups(
        file_path: str,
        precondition: FileRevisionPrecondition | None = None,
        remove_backups: bool = True,
        *,
        backup_hashes: Mapping[str, str] | None = None,
        retained_active_claim: dict[str, str] | None = None,
        retained_backup_claims: dict[str, str] | None = None,
    ) -> bool:
        """Remove a blueprint file and its backups, CAS-checked when given.

        The reviewed file is claimed with an atomic rename and re-verified
        before unlinking, so a replacement arriving after review survives.
        With ``remove_backups`` False only the active file is removed, so
        callers can defer backup cleanup until deletion is final. With
        ``retained_active_claim``, the caller owns the active claim until
        acceptance; startup can recover it if deletion is interrupted. With
        ``retained_backup_claims``, verified backups are moved into
        recoverable claims for the caller to restore or retire. Returns
        True only when the file is absent and every requested removal
        completed; False means the caller should retry later.

        Raises:
            FileRevisionMismatchError: If the file no longer matches the
                reviewed revision.
        """
        # A plain no-op in a nonexistent directory has no names to sync.
        # Reviewed deletions may be retries of an unconfirmed unlink.
        if (
            (precondition is None or not precondition.must_exist)
            and not retained_active_claim
            and not retained_backup_claims
            and BlueprintFileStore.path_is_absent(os.path.dirname(file_path) or ".")
        ):
            return precondition is None or BlueprintFileStore.confirm_deletion(
                file_path, include_backups=remove_backups
            )
        try:
            owned_claim = (retained_active_claim or {}).get(file_path)
            unresolved_claims = [
                claim
                for claim in BlueprintFileStore._find_orphaned_claims(file_path)
                if claim != owned_claim
            ]
            if unresolved_claims:
                BlueprintFileStore._recover_claims_for_target(file_path, unresolved_claims)
                unresolved_claims = [
                    claim
                    for claim in BlueprintFileStore._find_orphaned_claims(file_path)
                    if claim != owned_claim
                ]
        except OSError as err:
            # Unconfirmed claim scan: fail closed before any mutation.
            _LOGGER.warning("Could not confirm claim state for '%s': %s", file_path, err)
            return False
        if unresolved_claims:
            # Unresolved claim blocks deletion (resurrection risk).
            _LOGGER.warning(
                "Unrecovered claim remains for '%s'; refusing deletion until it is resolved",
                file_path,
            )
            return False
        if precondition is not None:
            BlueprintFileStore._verify_current_revision(file_path, precondition)
            if precondition.must_exist:
                try:
                    # Probe hard links before claiming.
                    BlueprintFileStore._ensure_hard_link_support(
                        file_path, os.path.dirname(file_path) or "."
                    )
                    claim_path = BlueprintFileStore._claim_revision_path(file_path)
                except OSError as err:
                    _LOGGER.warning("Could not prepare claim for '%s': %s", file_path, err)
                    return False
                try:
                    BlueprintFileStore._claim_revision(file_path, claim_path)
                except FileNotFoundError:
                    if retained_active_claim is not None:
                        # The caller requires a retained claim as proof
                        # this submission owns the reviewed revision.
                        # The file vanished between verification and the
                        # claim rename, so no claim exists: report a
                        # mismatch even though the path is now absent,
                        # forcing a fresh missing-file review before any
                        # backup cleanup. Without a retained claim, the
                        # absent path already satisfies the removal.
                        raise FileRevisionMismatchError(
                            "Blueprint was deleted after the operation was prepared"
                        ) from None
                    if not BlueprintFileStore.path_is_absent(file_path):
                        raise FileRevisionMismatchError(
                            "Blueprint was replaced after the deletion was prepared"
                        ) from None
                except FileRevisionMismatchError:
                    raise
                except OSError as err:
                    _LOGGER.warning("Could not claim blueprint file '%s': %s", file_path, err)
                    return False
                else:
                    try:
                        BlueprintFileStore._verify_current_revision(claim_path, precondition)
                    except FileRevisionMismatchError:
                        BlueprintFileStore._restore_claimed_file(claim_path, file_path)
                        raise
                    except OSError as err:
                        # Restore best-effort; False for caller retry.
                        BlueprintFileStore._restore_claimed_file(claim_path, file_path)
                        _LOGGER.warning(
                            "Could not verify claimed blueprint '%s': %s", file_path, err
                        )
                        return False
                    # Re-verify before unlink (retained-fd edits); see module docstring.
                    try:
                        BlueprintFileStore._verify_current_revision(claim_path, precondition)
                    except FileRevisionMismatchError:
                        BlueprintFileStore._restore_claimed_file(claim_path, file_path)
                        raise
                    except OSError as err:
                        BlueprintFileStore._restore_claimed_file(claim_path, file_path)
                        _LOGGER.warning(
                            "Could not re-verify claimed blueprint '%s': %s", file_path, err
                        )
                        return False
                    if retained_active_claim is not None:
                        retained_active_claim[file_path] = claim_path
                    else:
                        try:
                            os.remove(claim_path)
                        except OSError as err:
                            _LOGGER.warning(
                                "Failed to remove claimed blueprint file '%s': %s",
                                claim_path,
                                err,
                            )
                            BlueprintFileStore._restore_claimed_file(claim_path, file_path)
                            return False
                    try:
                        _sync_required_directory(os.path.dirname(file_path) or ".")
                    except OSError as err:
                        _LOGGER.warning(
                            "Directory fsync failed after claiming '%s': %s", file_path, err
                        )
                        return False
        elif os.path.isfile(file_path):
            try:
                os.remove(file_path)
            except FileNotFoundError:
                pass
            except OSError as err:
                _LOGGER.warning("Failed to remove blueprint file '%s': %s", file_path, err)
                return False

        if not BlueprintFileStore.path_is_absent(file_path):
            _LOGGER.warning(
                "Blueprint file '%s' is still present; skipping backup removal", file_path
            )
            return False
        if not remove_backups:
            try:
                _sync_required_directory(os.path.dirname(file_path) or ".")
            except OSError as err:
                _LOGGER.warning("Directory fsync failed after removing '%s': %s", file_path, err)
                return False
            return BlueprintFileStore.path_is_absent(file_path)

        try:
            # Ignore only claims explicitly retained by this deletion. Other
            # claims could otherwise reappear as numbered backups on startup.
            owned_claims = set((retained_backup_claims or {}).values())
            claims_by_target = BlueprintFileStore.find_backup_claims(file_path)
            for target, claims in claims_by_target.items():
                if unowned := [claim for claim in claims if claim not in owned_claims]:
                    BlueprintFileStore._recover_claims_for_target(target, unowned)
                    if any(not BlueprintFileStore.path_is_absent(claim) for claim in unowned):
                        return False
            backup_files = BlueprintFileStore._find_backup_files(
                file_path, min_version=0, strict=True
            )
        except OSError as err:
            _LOGGER.warning("Failed to scan directory for backups of '%s': %s", file_path, err)
            return False

        # Hash and retained-claim keys may use a different lexical
        # spelling than the directory scan (``bp.yaml.bak.1`` versus
        # ``./bp.yaml.bak.1``); compare them normalized so a valid
        # reviewed backup is not rejected for spelling alone.
        normalized_backup_hashes = {
            _normalize_path_spelling(path): digest for path, digest in (backup_hashes or {}).items()
        }
        normalized_retained_backups = (
            {_normalize_path_spelling(path) for path in retained_backup_claims}
            if retained_backup_claims is not None
            else None
        )
        cleanup_failed = False
        for _, backup_path in backup_files:
            if not BlueprintFileStore.path_is_absent(file_path):
                _LOGGER.warning("Blueprint file '%s' reappeared; preserving backups", file_path)
                return False
            try:
                if backup_hashes is None:
                    if retained_backup_claims is not None:
                        # Retained recovery claims require a verified digest
                        # per backup; never unlink unrecoverably here.
                        cleanup_failed = True
                        continue
                    os.remove(backup_path)
                    continue
                normalized_backup = _normalize_path_spelling(backup_path)
                digest = normalized_backup_hashes.get(normalized_backup)
                if digest is None or (
                    normalized_retained_backups is not None
                    and normalized_backup in normalized_retained_backups
                ):
                    cleanup_failed = True
                    continue
                link_backup = digest.startswith("symlink:")
                if link_backup:
                    claim_path = BlueprintFileStore._backup_link_claim(backup_path, digest)
                    if not BlueprintFileStore.path_is_absent(claim_path):
                        cleanup_failed = True
                        continue
                else:
                    claim_path = BlueprintFileStore._claim_revision_path(backup_path)
                BlueprintFileStore._claim_revision(backup_path, claim_path)
                keep_claim = False
                try:
                    if BlueprintFileStore.backup_revision(claim_path) != digest:
                        cleanup_failed = True
                        continue
                    if retained_backup_claims is None:
                        os.remove(claim_path)
                    else:
                        retained_backup_claims[backup_path] = claim_path
                    keep_claim = True
                finally:
                    if not keep_claim:
                        BlueprintFileStore._restore_claimed_file(claim_path, backup_path)
            except (OSError, FileRevisionMismatchError) as err:
                _LOGGER.warning("Failed to remove blueprint backup '%s': %s", backup_path, err)
                cleanup_failed = True

        if not cleanup_failed or retained_backup_claims:
            try:
                _sync_required_directory(os.path.dirname(file_path) or ".")
            except OSError as err:
                _LOGGER.warning("Directory fsync failed after removing '%s': %s", file_path, err)
                return False
        if cleanup_failed or not BlueprintFileStore.path_is_absent(file_path):
            return False
        owned_claims = set((retained_backup_claims or {}).values())
        try:
            claims_clear = all(
                claim in owned_claims
                for claims in BlueprintFileStore.find_backup_claims(file_path).values()
                for claim in claims
            )
        except OSError as err:
            _LOGGER.warning("Failed to verify backup claims for '%s': %s", file_path, err)
            return False
        if not claims_clear:
            return False
        if BlueprintFileStore._backup_namespace_remaining(file_path):
            _LOGGER.warning("Backup namespace entries remain for '%s'", file_path)
            return False
        return BlueprintFileStore.path_is_absent(file_path)

    @staticmethod
    def _matches_backup_link_claim(claim_path: str, revision: str) -> bool:
        """Check a parsed claim using its original format, even after migration."""
        _, token, suffix = os.path.basename(claim_path).rsplit(".", 2)
        digest = hashlib.sha256(os.fsencode(revision))
        if suffix == "link":
            return token == digest.hexdigest()
        encoded = base64.urlsafe_b64encode(digest.digest()).rstrip(b"=").decode("ascii")
        return token == encoded[: len(token)]

    @staticmethod
    def _backup_link_claim(path: str, revision: str) -> str:
        """Encode the reviewed link revision so restart can verify ownership."""
        directory = os.path.dirname(path) or "."
        name = os.path.basename(path)
        digest = hashlib.sha256(os.fsencode(revision))
        limit = os.pathconf(directory, "PC_NAME_MAX")
        full = f".{name}.{digest.hexdigest()}.link"
        if limit < 0 or len(os.fsencode(full)) <= limit:
            return os.path.join(directory, full)
        # Preserve the exact slot for tree discovery. Use all available
        # bytes, with the same minimum token width as compact regular claims.
        name = BlueprintFileStore._backup_claim_name(name, limit)
        width = limit - len(os.fsencode(f".{name}..l"))
        if width < 6:
            raise OSError(errno.ENAMETOOLONG, "No room for a backup link claim", path)
        token = base64.urlsafe_b64encode(digest.digest()).rstrip(b"=").decode("ascii")
        return os.path.join(directory, f".{name}.{token[:width]}.l")

    @staticmethod
    def backup_revision(path: str) -> str | None:
        """Identify a backup by file content or by the link itself, never its referent."""
        if stat.S_ISLNK(os.lstat(path).st_mode):
            return "symlink:" + os.readlink(path)
        return BlueprintFileStore.hash_file_if_regular(path)

    @staticmethod
    def find_backup_claims(file_path: str) -> dict[str, list[str]]:
        """Find recoverable claims for numbered backups of this blueprint."""
        directory = os.path.dirname(file_path) or "."
        prefix = os.path.basename(file_path) + ".bak."
        claims: dict[str, list[str]] = {}
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    target = BlueprintFileStore._parse_claim_target_name(entry.name)
                    if target is not None and target.startswith(prefix):
                        suffix = target[len(prefix) :]
                        if suffix.isascii() and suffix.isdecimal():
                            backup_path = os.path.join(directory, target)
                            claims.setdefault(backup_path, []).append(entry.path)
        except FileNotFoundError:
            pass
        return claims

    @staticmethod
    def recover_backup_claims(file_path: str) -> bool:
        """Restore retained backups without overwriting newer occupants."""
        claims = BlueprintFileStore.find_backup_claims(file_path)
        for target, paths in claims.items():
            BlueprintFileStore._recover_claims_for_target(target, paths)
        return not BlueprintFileStore.find_backup_claims(file_path)

    @staticmethod
    def retain_deletion_rollback(file_path: str, claim: str) -> str:
        """Keep a restart-recoverable link until the last consumer check."""
        rollback = BlueprintFileStore._claim_revision_path(file_path)
        os.link(claim, rollback, follow_symlinks=False)
        _sync_required_directory(os.path.dirname(file_path) or ".")
        return rollback

    @staticmethod
    def recover_deletion_rollback(file_path: str) -> bool:
        """Relink a retained revision or preserve a replacement before falling back to bytes."""
        BlueprintFileStore._recover_orphaned_claims(file_path)
        if BlueprintFileStore._find_orphaned_claims(file_path):
            raise OSError(f"Unconfirmed deletion rollback for {file_path}")
        return BlueprintFileStore._path_presence(file_path) == "present"

    @staticmethod
    def retire_deletion_claims(
        file_path: str,
        claims: Mapping[str, str],
        active_revision: FileRevisionPrecondition | None = None,
        *,
        backup_hashes: Mapping[str, str] | None = None,
        retained_backups: Iterable[str] = (),
        rollback_sync_pending: bool = False,
    ) -> None:
        """Permanently remove reviewed file or backup claims after acceptance."""
        normalized_backup_hashes = {
            _normalize_path_spelling(path): digest for path, digest in (backup_hashes or {}).items()
        }
        normalized_file_path = _normalize_path_spelling(file_path)

        def _verify_claim(target: str, claim: str) -> None:
            """Reject stale consent before unlinking each individual claim."""
            if _normalize_path_spelling(target) == normalized_file_path:
                if active_revision is None:
                    raise FileRevisionMismatchError(f"No reviewed revision for {target}")
                BlueprintFileStore._verify_current_revision(claim, active_revision)
            else:
                digest = normalized_backup_hashes.get(_normalize_path_spelling(target))
                if digest is None or BlueprintFileStore.backup_revision(claim) != digest:
                    raise FileRevisionMismatchError(f"Unverified backup revision for {target}")
            if not BlueprintFileStore.path_is_absent(file_path):
                raise FileRevisionMismatchError(f"Blueprint reappeared at {file_path}")

        retained = set(retained_backups)

        def _unexpected_backup(owned: set[str]) -> bool:
            """Include hidden backup claims that startup could restore."""
            return BlueprintFileStore._backup_namespace_remaining(file_path, strict=True) or any(
                claim not in owned
                for paths in BlueprintFileStore.find_backup_claims(file_path).values()
                for claim in paths
            )

        if _unexpected_backup(retained.union(claims.values())):
            raise FileBackupNamespaceConflictError(f"New backup appeared for {file_path}")
        for retired, (target, claim) in enumerate(claims.items()):
            try:
                _verify_claim(target, claim)
            except FileRevisionMismatchError as err:
                if retired:
                    raise OSError("Deletion claims already partially retired") from err
                raise
            os.remove(claim)
        try:
            _sync_required_directory(os.path.dirname(file_path) or ".")
        except OSError as err:
            # The rollback link's mandatory barrier covers both unlinks.
            # Still verify absence and the backup namespace on this pass.
            if not rollback_sync_pending:
                raise FileDeletionSyncError(str(err)) from err
        if not BlueprintFileStore.path_is_absent(file_path):
            raise FileDeletionSyncError(f"Could not confirm absence of {file_path}")
        try:
            unexpected = _unexpected_backup(retained)
        except OSError as err:
            raise FileDeletionSyncError(str(err)) from err
        if unexpected:
            if active_revision is not None:
                # The active unlink is durable, but the retained backups can
                # still be restored along with the reviewed active bytes.
                raise FileRevisionMismatchError(f"New backup appeared for {file_path}")
            raise FileDeletionSyncError(f"New backup appeared for {file_path}")
        if not BlueprintFileStore.path_is_absent(file_path):
            raise FileDeletionSyncError(f"Blueprint reappeared at {file_path}")

    @staticmethod
    def confirm_deletion(file_path: str, *, include_backups: bool = True) -> bool:
        """Retry the directory barrier before retiring deletion recovery."""
        try:
            directory = os.path.dirname(file_path) or "."
            missing = file_path
            while BlueprintFileStore.path_is_absent(directory):
                missing = directory
                directory = os.path.dirname(directory) or "."
            ancestor = os.lstat(directory)
            if not stat.S_ISDIR(ancestor.st_mode):
                return False
            _sync_required_directory(directory)
            return (
                BlueprintFileStore.path_is_absent(missing)
                and BlueprintFileStore.path_is_absent(file_path)
                and not BlueprintFileStore._find_orphaned_claims(file_path)
                and (
                    not include_backups
                    or (
                        not BlueprintFileStore.find_backup_claims(file_path)
                        and not BlueprintFileStore._backup_namespace_remaining(file_path)
                    )
                )
                and os.path.samestat(ancestor, os.lstat(directory))
                and BlueprintFileStore.path_is_absent(missing)
                and BlueprintFileStore.path_is_absent(file_path)
            )
        except OSError:
            return False

    @staticmethod
    def confirm_file_commit(file_path: str, expected_hash: str) -> bool:
        """Sync matching bytes and their directory entry, checking both identities."""
        try:
            before = BlueprintFileStore._file_identity(os.lstat(file_path))
            return (
                BlueprintFileStore._hash_regular_file(file_path, sync_if_hash=expected_hash)
                == expected_hash
                and BlueprintFileStore._file_identity(os.lstat(file_path)) == before
            )
        except OSError:
            return False

    @staticmethod
    def confirm_file_commit_identity(
        file_path: str, expected_hash: str
    ) -> tuple[int, int, int, int, int] | None:
        """Confirm a file commit and return its stable identity, or None.

        ``None`` means the file is confirmed superseded (absent,
        non-regular, different bytes, or changed identity). Temporary
        storage failures raise ``OSError`` so callers can retry instead
        of mistaking them for a confirmed mismatch.
        """
        try:
            before_stat = os.lstat(file_path)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(before_stat.st_mode):
            return None
        before = BlueprintFileStore._file_identity(before_stat)
        try:
            observed = BlueprintFileStore._hash_regular_file(
                file_path, sync_if_hash=expected_hash, raise_permission_errors=True
            )
        except FileRevisionMismatchError:
            return None
        if observed != expected_hash:
            return None
        try:
            after = BlueprintFileStore._file_identity(os.lstat(file_path))
        except FileNotFoundError:
            return None
        return before if after == before else None

    @staticmethod
    def confirm_recovered_identity(
        file_path: str, expected_hash: str, token: str | None
    ) -> tuple[tuple[int, int, int, int, int] | None, bool]:
        """Confirm a recovered commit in one pass, optionally via its receipt.

        Returns the stable file identity (or None) and whether the worker
        receipt proved that this attempt committed the file. Hash, receipt,
        and final identity are checked in one synchronous pass so a
        replacement between checks cannot mix one writer's bytes with
        another's receipt or identity. A failed final stat or a temporary
        receipt-lookup failure also returns ``None`` so the caller defers
        recovery to a later scan instead of sealing unverified evidence.
        """
        try:
            before_stat = os.lstat(file_path)
            if not stat.S_ISREG(before_stat.st_mode):
                return None, False
            before = BlueprintFileStore._file_identity(before_stat)
            if (
                BlueprintFileStore._hash_regular_file(
                    file_path, sync_if_hash=expected_hash, raise_permission_errors=True
                )
                != expected_hash
            ):
                return None, False
            if BlueprintFileStore._file_identity(os.lstat(file_path)) != before:
                return None, False
        except OSError:
            return None, False
        try:
            receipt_confirmed = token is not None and BlueprintFileStore.confirm_commit_receipt(
                file_path, token, expected_hash
            )
        except OSError:
            return None, False
        try:
            if BlueprintFileStore._file_identity(os.lstat(file_path)) != before:
                return None, False
        except OSError:
            return None, False
        return before, receipt_confirmed

    @staticmethod
    def _confirm_backup_commit(file_path: str, expected_hash: str) -> None:
        """Confirm a rotated backup, preserving storage errors.

        Raises:
            FileRevisionMismatchError: The backup is missing, non-regular,
                carries different bytes, or changed identity.
            OSError: The backup bytes match but cannot be read or synced.
        """
        try:
            before_stat = os.lstat(file_path)
        except FileNotFoundError as err:
            raise FileRevisionMismatchError("Could not confirm rotated backup") from err
        if not stat.S_ISREG(before_stat.st_mode):
            raise FileRevisionMismatchError("Could not confirm rotated backup")
        before = BlueprintFileStore._file_identity(before_stat)
        # Strict: a permission failure propagates as the storage error it
        # is instead of being converted to None and misreported below.
        observed = BlueprintFileStore._hash_regular_file(
            file_path, sync_if_hash=expected_hash, raise_permission_errors=True
        )
        if observed != expected_hash:
            if observed is not None:
                raise FileRevisionMismatchError("Could not confirm rotated backup")
            # Hashing returned None for a file that was regular moments ago:
            # a disappearance or identity change is a mismatch. Anything
            # else is re-hashed strictly so a transient failure surfaces
            # as its original storage error, never as a revision change.
            try:
                current_stat = os.lstat(file_path)
            except FileNotFoundError as err:
                raise FileRevisionMismatchError("Could not confirm rotated backup") from err
            if not stat.S_ISREG(current_stat.st_mode) or (
                BlueprintFileStore._file_identity(current_stat) != before
            ):
                raise FileRevisionMismatchError("Could not confirm rotated backup")
            observed = BlueprintFileStore._hash_regular_file(
                file_path, sync_if_hash=expected_hash, raise_permission_errors=True
            )
            if observed != expected_hash:
                raise FileRevisionMismatchError("Could not confirm rotated backup")
        try:
            after = BlueprintFileStore._file_identity(os.lstat(file_path))
        except FileNotFoundError as err:
            raise FileRevisionMismatchError("Could not confirm rotated backup") from err
        if after != before:
            raise FileRevisionMismatchError("Could not confirm rotated backup")

    @staticmethod
    def _commit_receipt_path(file_path: str) -> str:
        """Return the durable worker-commit receipt path for one blueprint."""
        directory = os.path.dirname(file_path) or "."
        return os.path.join(directory, f".{os.path.basename(file_path)}.rcpt")

    @staticmethod
    def _write_commit_receipt(
        file_path: str, token: str, digest: str, staged_stat: os.stat_result
    ) -> bool:
        """Persist one attempt's commit receipt before the file is committed.

        The receipt binds the attempt token to the staged inode identity.
        The atomic commit links that same inode into place, so a later
        process can distinguish the worker's install from independently
        written matching bytes. Returns False only when the receipt name
        cannot fit this filesystem; other failures raise before commit.
        """
        directory = os.path.dirname(file_path) or "."
        receipt_name = f".{os.path.basename(file_path)}.rcpt"
        if len(os.fsencode(receipt_name)) > BlueprintFileStore._name_limit(directory):
            _LOGGER.debug("Commit receipt name too long for %s; skipping receipt", file_path)
            return False
        payload = "\n".join(
            (
                token,
                digest,
                str(staged_stat.st_dev),
                str(staged_stat.st_ino),
                str(staged_stat.st_size),
                str(staged_stat.st_mtime_ns),
            )
        ).encode("ascii")
        descriptor, temp_path = BlueprintFileStore._new_temp_path(file_path)
        try:
            try:
                stream = os.fdopen(descriptor, "wb")
            except Exception:
                with contextlib.suppress(OSError):
                    os.close(descriptor)
                raise
            with stream as receipt:
                receipt.write(payload)
                receipt.flush()
                os.fsync(receipt.fileno())
            os.replace(temp_path, BlueprintFileStore._commit_receipt_path(file_path))
            _sync_required_directory(directory)
        except Exception:
            with contextlib.suppress(FileNotFoundError):
                os.remove(temp_path)
            raise
        return True

    @staticmethod
    def confirm_commit_receipt(file_path: str, token: str, expected_hash: str) -> bool:
        """Return whether the durable receipt proves this attempt committed the file.

        Absence, content mismatches, and a symlink receipt return False;
        temporary storage failures (unreadable receipt, failed stat) raise
        ``OSError`` so callers can retry instead of losing the announcement.
        """
        try:
            current = os.lstat(file_path)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(current.st_mode):
            return False
        receipt_path = BlueprintFileStore._commit_receipt_path(file_path)
        try:
            descriptor = os.open(
                receipt_path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            )
        except FileNotFoundError:
            return False
        except OSError as err:
            if err.errno != errno.ELOOP:
                raise
            # O_NOFOLLOW refuses a symlink final component with ELOOP. That
            # entry can never be replaced by the recovery flow, so deferring
            # forever would strand the staged marker; treat it as the
            # invalid proof it is. A loop in an ancestor component is a
            # genuine storage error and stays retryable.
            try:
                receipt_stat = os.lstat(receipt_path)
            except FileNotFoundError:
                return False
            if stat.S_ISLNK(receipt_stat.st_mode):
                return False
            raise
        try:
            stream = os.fdopen(descriptor, "rb")
        except Exception:
            with contextlib.suppress(OSError):
                os.close(descriptor)
            raise
        with stream as receipt:
            if not stat.S_ISREG(os.fstat(receipt.fileno()).st_mode):
                return False
            payload = receipt.read(8192)
            if receipt.read(1):
                return False
        try:
            # A replacement during the receipt read must not inherit the
            # identity captured before it.
            current = os.lstat(file_path)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(current.st_mode):
            return False
        try:
            fields = payload.decode("ascii").splitlines()
            identity = tuple(int(field) for field in fields[2:])
            token_bytes = token.encode("ascii")
        except (UnicodeDecodeError, UnicodeEncodeError, ValueError):
            return False
        return (
            len(fields) == 6
            and secrets.compare_digest(fields[0].encode("ascii"), token_bytes)
            and fields[1] == expected_hash
            and identity
            == (
                current.st_dev,
                current.st_ino,
                current.st_size,
                current.st_mtime_ns,
            )
        )

    @staticmethod
    def discard_commit_receipt(file_path: str) -> bool:
        """Remove the commit receipt and sync its directory entry."""
        try:
            os.remove(BlueprintFileStore._commit_receipt_path(file_path))
        except FileNotFoundError:
            return False
        _sync_required_directory(os.path.dirname(file_path) or ".")
        return True

    @staticmethod
    def _new_temp_path(file_path: str) -> tuple[int, str]:
        """Create a unique temporary file in the target directory."""
        directory = os.path.realpath(os.path.dirname(file_path) or ".")
        with BlueprintFileStore._pending_dir_sync_lock:
            # Creation and sync run under one lock so another worker cannot
            # clear this chain's pending sync before makedirs lands.
            chain_parents: set[str] = set()
            current = directory
            while (parent := os.path.dirname(current)) != current:
                chain_parents.add(parent)
                if not os.path.isdir(current):
                    BlueprintFileStore._pending_dir_syncs.add(parent)
                current = parent
            os.makedirs(directory, exist_ok=True)
            # Failed syncs stay pending for the next allocation on the same chain.
            own_pending = sorted(
                chain_parents & BlueprintFileStore._pending_dir_syncs,
                key=lambda path: (path.count(os.sep), path),
            )
            for ancestor in own_pending:
                _sync_required_directory(ancestor)
                BlueprintFileStore._pending_dir_syncs.discard(ancestor)
        prefix = f".{os.path.basename(file_path)}."
        # At the staging boundary .tmp fits but .plan, .drop and .edit
        # need one more byte. Reserve it in the shared recovery token.
        if len(os.fsencode(prefix)) + 8 + len(".tmp") == BlueprintFileStore._name_limit(directory):
            for _attempt in range(100):
                token = "".join(secrets.choice(_CLAIM_ALPHABET) for _ in range(7))
                path = os.path.join(directory, f"{prefix}{token}.tmp")
                try:
                    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600), path
                except FileExistsError:
                    continue
            raise OSError("Could not allocate a unique staging path")
        return tempfile.mkstemp(
            prefix=prefix,
            suffix=".tmp",
            dir=directory,
        )

    @staticmethod
    def _write_temp(file_path: str, content: str | bytes) -> tuple[str, str]:
        """Write, fsync, and read back-hash content in a temporary file."""
        # Encode (and hash) before allocating any temporary resource so an
        # encoding failure cannot leak a descriptor or temp file.
        encoded = content.encode("utf-8") if isinstance(content, str) else content
        digest = hashlib.sha256(encoded).hexdigest()
        descriptor, temp_path = BlueprintFileStore._new_temp_path(file_path)
        try:
            try:
                stream = os.fdopen(descriptor, "w+b")
            except Exception:
                with contextlib.suppress(OSError):
                    os.close(descriptor)
                raise
            with stream as file:
                file.write(encoded)
                file.flush()
                os.fsync(file.fileno())
                file.seek(0)
                read_back = hashlib.sha256(file.read()).hexdigest()
            if read_back != digest:
                raise OSError("Temporary blueprint content verification failed")
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(temp_path)
            raise
        return temp_path, digest

    @staticmethod
    def _file_identity(stat_result: os.stat_result) -> tuple[int, int, int, int, int]:
        """Return (device, inode, size, mtime_ns, ctime_ns) identifying one file state."""
        return (
            stat_result.st_dev,
            stat_result.st_ino,
            stat_result.st_size,
            stat_result.st_mtime_ns,
            stat_result.st_ctime_ns,
        )

    @staticmethod
    def hash_file_if_regular(file_path: str) -> str | None:
        """Hash a regular file, returning None if absent or non-regular."""
        return BlueprintFileStore._hash_regular_file(file_path)

    @staticmethod
    def _hash_regular_file(
        file_path: str,
        *,
        sync_if_hash: str | None = None,
        raise_permission_errors: bool = False,
    ) -> str | None:
        """Hash a regular file from one descriptor; None if absent or non-regular.

        With ``sync_if_hash``, sync a matching file and its directory before rechecking its
        identity. An unreadable backup cannot prove a completed rotation, so
        permission failures then return None unless
        ``raise_permission_errors`` asks for the original storage error. In
        that mode pathname-stat storage failures propagate too; only
        disappearance (or an observed identity difference) is a mismatch.

        Raises:
            FileRevisionMismatchError: If the file changed while being hashed.
            OSError: If the file cannot be opened for a reason other than
                absence or a symlink loop (permission, I/O, exhaustion).
        """
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            descriptor = os.open(file_path, flags)
        except OSError as err:
            if err.errno in (errno.ENOENT, errno.ELOOP) or (
                sync_if_hash is not None
                and not raise_permission_errors
                and isinstance(err, PermissionError)
            ):
                return None
            raise
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                return None
            # The digest must describe the file currently at the path, not
            # merely the inode opened moments ago: if the path now resolves
            # to a different file, the observed bytes are not its content.
            try:
                path_stat = os.stat(file_path, follow_symlinks=False)
            except OSError as err:
                # Disappearance is a change; other stat failures are storage
                # errors strict callers must not misreport as supersession.
                if raise_permission_errors and err.errno not in (
                    errno.ENOENT,
                    errno.ENOTDIR,
                ):
                    raise
                raise FileRevisionMismatchError("File changed while being hashed") from err
            if BlueprintFileStore._file_identity(path_stat) != BlueprintFileStore._file_identity(
                before
            ):
                raise FileRevisionMismatchError("File changed while being hashed")
            digest = hashlib.sha256()
            file = os.fdopen(descriptor, "rb")
            descriptor = -1
            try:
                while chunk := file.read(64 * 1024):
                    digest.update(chunk)
                file_hash = digest.hexdigest()
                if file_hash == sync_if_hash:
                    os.fsync(file.fileno())
                    _sync_required_directory(os.path.dirname(file_path) or ".")
                # Keep the descriptor open through the final path check so
                # size/mtime compare against the bytes actually read.
                after = os.fstat(file.fileno())
                if BlueprintFileStore._file_identity(after) != (
                    BlueprintFileStore._file_identity(before)
                ):
                    raise FileRevisionMismatchError("File changed while being hashed")
                try:
                    final_path_stat = os.stat(file_path, follow_symlinks=False)
                except OSError as err:
                    if raise_permission_errors and err.errno not in (
                        errno.ENOENT,
                        errno.ENOTDIR,
                    ):
                        raise
                    raise FileRevisionMismatchError("File changed while being hashed") from err
                if BlueprintFileStore._file_identity(final_path_stat) != (
                    BlueprintFileStore._file_identity(before)
                ):
                    raise FileRevisionMismatchError("File changed while being hashed")
            finally:
                file.close()
            return file_hash
        finally:
            if descriptor >= 0:
                with contextlib.suppress(OSError):
                    os.close(descriptor)

    @staticmethod
    def _hash_file(file_path: str) -> str:
        """Hash a file expected to be a readable regular file."""
        digest = BlueprintFileStore.hash_file_if_regular(file_path)
        if digest is None:
            raise OSError(f"Cannot hash missing or non-regular file: {file_path}")
        return digest

    @staticmethod
    def _validate_canonical_file_path(file_path: str) -> None:
        """Reject a symlink at the final path component."""
        if os.path.islink(file_path):
            raise FileRevisionMismatchError(
                "Blueprint path became a symlink after the operation was prepared"
            )

    @staticmethod
    def capture_precondition(file_path: str) -> FileRevisionPrecondition:
        """Capture the current regular-file revision for a later mutation."""
        BlueprintFileStore._validate_canonical_file_path(file_path)
        try:
            stat_result = os.stat(file_path, follow_symlinks=False)
        except FileNotFoundError:
            return FileRevisionPrecondition.missing()
        if not stat.S_ISREG(stat_result.st_mode):
            raise FileRevisionMismatchError("Blueprint target is not a regular file")
        digest = BlueprintFileStore.hash_file_if_regular(file_path)
        if digest is None:
            raise FileRevisionMismatchError("Blueprint changed while being reviewed")
        return FileRevisionPrecondition.existing(digest)

    @staticmethod
    def read_revision_snapshot(
        file_path: str, allow_missing: bool = False
    ) -> tuple[str, FileRevisionPrecondition]:
        """Read the target once, returning its text and bound precondition.

        If allowed, initial absence returns empty text and a missing
        precondition. Changes during the read still fail the review.
        """
        data, precondition = BlueprintFileStore.read_revision_bytes(file_path, allow_missing)
        return data.decode("utf-8"), precondition

    @staticmethod
    def read_revision_bytes(
        file_path: str, allow_missing: bool = False
    ) -> tuple[bytes, FileRevisionPrecondition]:
        """Read stable bytes and bind their hash to a later file mutation.

        Raises:
            FileRevisionMismatchError: If the target is absent, not a
                regular file, a symlink, or changed while being read.
        """
        BlueprintFileStore._validate_canonical_file_path(file_path)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            descriptor = os.open(file_path, flags)
        except FileNotFoundError as err:
            if allow_missing and BlueprintFileStore.path_is_absent(file_path):
                return b"", FileRevisionPrecondition.missing()
            raise FileRevisionMismatchError(
                "Blueprint was deleted after the operation was prepared"
            ) from err
        except OSError as err:
            if err.errno == errno.ELOOP:
                # ``O_NOFOLLOW`` met a symlink that landed after the
                # canonical-path precheck: a revision mismatch, not a
                # generic I/O failure.
                raise FileRevisionMismatchError(
                    "Blueprint path became a symlink after the operation was prepared"
                ) from err
            raise
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise FileRevisionMismatchError("Blueprint target is not a regular file")
            try:
                path_stat = os.stat(file_path, follow_symlinks=False)
            except OSError as err:
                raise FileRevisionMismatchError("File changed while being read") from err
            if BlueprintFileStore._file_identity(path_stat) != BlueprintFileStore._file_identity(
                before
            ):
                raise FileRevisionMismatchError("File changed while being read")
            chunks: list[bytes] = []
            file = os.fdopen(descriptor, "rb")
            descriptor = -1
            try:
                while chunk := file.read(64 * 1024):
                    chunks.append(chunk)
                # Descriptor stays open through the final path check.
                after = os.fstat(file.fileno())
                if BlueprintFileStore._file_identity(after) != (
                    BlueprintFileStore._file_identity(before)
                ):
                    raise FileRevisionMismatchError("File changed while being read")
                try:
                    final_path_stat = os.stat(file_path, follow_symlinks=False)
                except OSError as err:
                    raise FileRevisionMismatchError("File changed while being read") from err
                if BlueprintFileStore._file_identity(final_path_stat) != (
                    BlueprintFileStore._file_identity(before)
                ):
                    raise FileRevisionMismatchError("File changed while being read")
            finally:
                file.close()
        finally:
            if descriptor >= 0:
                with contextlib.suppress(OSError):
                    os.close(descriptor)
        data = b"".join(chunks)
        digest = hashlib.sha256(data).hexdigest()
        return data, FileRevisionPrecondition.existing(digest)

    @staticmethod
    def _verify_current_revision(
        file_path: str,
        precondition: FileRevisionPrecondition | None,
    ) -> None:
        """Verify the target still matches ``precondition`` by content hash."""
        BlueprintFileStore._validate_canonical_file_path(file_path)
        if precondition is None:
            try:
                current = os.lstat(file_path)
            except FileNotFoundError:
                return
            if not stat.S_ISREG(current.st_mode):
                raise FileRevisionMismatchError("Blueprint target is not a regular file")
            return
        if not precondition.must_exist:
            if not BlueprintFileStore.path_is_absent(file_path):
                raise FileRevisionMismatchError(
                    "Blueprint was created after the operation was prepared"
                )
            return
        digest = BlueprintFileStore.hash_file_if_regular(file_path)
        if digest is None:
            if BlueprintFileStore.path_is_absent(file_path):
                raise FileRevisionMismatchError(
                    "Blueprint was deleted after the operation was prepared"
                )
            raise FileRevisionMismatchError("Blueprint target is not a readable regular file")
        if digest != precondition.content_hash:
            raise FileRevisionMismatchError(
                "Blueprint content changed after the operation was prepared"
            )

    @staticmethod
    def _backup_layout(
        file_path: str, slots: int, original_layout: list[bytes] | None = None
    ) -> list[bytes]:
        """Identify slot occupants across renames, including gaps and symlinks."""
        layout: list[bytes] = []
        for index in range(1, slots + 1):
            path = BlueprintFileStore.backup_path(file_path, index)
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                layout.append(b"-")
            else:
                # A moved inode can already occupy the last slot on replay.
                # Older plans and the occupant to discard still require a digest.
                identity = f"{info.st_dev}:{info.st_ino}".encode()
                if (index < slots if original_layout is None else identity in original_layout) and (
                    stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
                ):
                    layout.append(identity)
                    continue
                record = BlueprintFileStore._backup_record(path, info)
                if original_layout is None and identity in layout:
                    # Hard links to the discarded slot share its revision.
                    layout = [record if entry == identity else entry for entry in layout]
                layout.append(record)
        return layout

    @staticmethod
    def _backup_record(path: str, info: os.stat_result) -> bytes:
        """Bind a discardable slot to its inode and content (or link text)."""
        revision = BlueprintFileStore.backup_revision(path)
        if revision is None:
            raise OSError(f"Cannot verify backup slot: {path}")
        digest = hashlib.sha256(os.fsencode(revision)).hexdigest()
        return f"{info.st_dev}:{info.st_ino}:{digest}".encode()

    @staticmethod
    def _verified_shift_slot(path: str, planned: bytes) -> os.stat_result:
        """Check a shift endpoint against the saved inode or full revision."""
        info = os.lstat(path)
        record = f"{info.st_dev}:{info.st_ino}".encode()
        if planned.count(b":") == 2:
            record = BlueprintFileStore._backup_record(path, info)
        if record != planned:
            raise OSError("Backup changed during restore shift")
        return info

    @staticmethod
    def _discard_planned_backup(path: str, claim: str, expected: bytes) -> None:
        """Settle a plan-owned discard, preserving an unexpected occupant."""
        try:
            if BlueprintFileStore._backup_record(claim, os.lstat(claim)) != expected:
                raise OSError("Backup changed during restore discard")
            os.remove(claim)
        except OSError:
            BlueprintFileStore._restore_claimed_file(claim, path)
            raise

    @staticmethod
    def _restore_displaced_slots(
        file_path: str, stem: str, slots: int, *, resuming: bool = False
    ) -> None:
        """Undo interrupted shift claims before replaying or abandoning a plan."""
        for version in range(1, slots + 1):
            if version == slots and resuming:
                # The rotation itself verifies and settles the planned discard.
                break
            claim = stem + (".drop" if version == slots else f".s{version}")
            BlueprintFileStore._return_displaced_slot(
                BlueprintFileStore.backup_path(file_path, version), claim
            )

    @staticmethod
    def _return_displaced_slot(path: str, discard: str) -> None:
        """Return a displaced slot without overwriting another occupant."""
        if BlueprintFileStore.path_is_absent(discard) or BlueprintFileStore._discard_claim_guard(
            discard
        ):
            return
        if BlueprintFileStore.path_is_absent(path):
            if not BlueprintFileStore._restore_claimed_file(discard, path):
                raise OSError("Could not restore displaced backup")
            return
        # A prior relink may have landed before its directory sync failed.
        _sync_required_directory(os.path.dirname(path) or ".")
        if not os.path.samestat(os.lstat(discard), os.lstat(path)):
            raise OSError("Displaced backup slot is occupied")
        os.remove(discard)

    @staticmethod
    def _probe_restore_shift(source: str, planned: bytes) -> None:
        """Probe both extra links required by a shift on the actual slot inode."""
        with tempfile.TemporaryDirectory(dir=os.path.dirname(source) or ".") as stage:
            private = os.path.join(stage, "slot")
            os.link(source, private, follow_symlinks=False)
            BlueprintFileStore._verified_shift_slot(private, planned)
            os.link(private, os.path.join(stage, "next"), follow_symlinks=False)

    @staticmethod
    def _confirm_restore_copy(path: str, digest: str) -> None:
        """Require durable bytes and a stable directory entry before consuming another copy."""
        if BlueprintFileStore._hash_regular_file(path, sync_if_hash=digest) != digest:
            raise OSError("Restore recovery copy changed during confirmation")

    @staticmethod
    def _preserve_restore_witness(file_path: str, witness: str, slots: int) -> None:
        """Keep a displaced restore revision if rotation already consumed its slot."""
        digest = BlueprintFileStore.hash_file_if_regular(witness)
        if not digest:
            raise OSError("Cannot verify restore witness")
        stem = os.path.splitext(witness)[0]
        saved = stem + ".rev"
        saved_hash = BlueprintFileStore.hash_file_if_regular(saved)
        if saved_hash:
            # A prior recovery may have linked the witness before sync failed.
            if not os.path.samestat(os.lstat(saved), os.lstat(witness)):
                plan, _ = BlueprintFileStore.read_revision_bytes(stem + ".plan")
                if saved_hash.encode() != plan.partition(b"\n")[0]:
                    raise OSError("Restore recovery copy changed before preservation")
            BlueprintFileStore._confirm_restore_copy(saved, saved_hash)
            if saved_hash == digest:
                return
        for n in range(1, slots + 1):
            slot = BlueprintFileStore.backup_path(file_path, n)
            # An unreadable slot cannot prove the witness is redundant.
            with contextlib.suppress(OSError):
                if BlueprintFileStore._hash_regular_file(slot, sync_if_hash=digest) == digest:
                    return
        # A verified independent copy predates any in-place edit of the witness.
        destination = stem + ".edit" if saved_hash else saved
        try:
            os.link(witness, destination)
        except FileExistsError:
            if not os.path.samestat(os.lstat(destination), os.lstat(witness)):
                raise
        BlueprintFileStore._confirm_restore_copy(destination, digest)

    @staticmethod
    def _save_restore_copy(file_path: str, saved: str, content: str | bytes, expected: str) -> None:
        """Publish independent restore bytes without replacing an existing witness."""
        copy_path, copy_hash = BlueprintFileStore._write_temp(file_path, content)
        try:
            if copy_hash != expected:
                raise OSError("Restored blueprint changed before rotation")
            os.link(copy_path, saved)
        finally:
            os.remove(copy_path)

    @staticmethod
    def _rotate_restore(
        file_path: str, claim_path: str, slots: int, staged_stat: os.stat_result
    ) -> bool:
        """Retire a restore only after the prior revision is durable in slot one."""
        plan, _ = BlueprintFileStore.read_revision_bytes(os.path.splitext(claim_path)[0] + ".plan")
        lines = plan.splitlines()
        if len(lines) != slots + 2:
            raise OSError("Incomplete restore plan")
        expected, previous, *layout = lines
        active = BlueprintFileStore.hash_file_if_regular(file_path)
        if active is None:
            raise OSError("Cannot verify restored blueprint")
        if active.encode() != expected:
            return False
        digest = BlueprintFileStore.hash_file_if_regular(claim_path)
        if not digest or digest.encode() != previous:
            raise OSError("Restore claim changed before rotation")
        # The .tmp witness identifies the installed inode, but an in-place
        # edit changes both names. Save independent bytes before consuming
        # any backup slot, including when resuming an interrupted rotation.
        saved = os.path.splitext(claim_path)[0] + ".rev"
        if BlueprintFileStore.path_is_absent(saved):
            content, _ = BlueprintFileStore.read_revision_bytes(file_path)
            BlueprintFileStore._save_restore_copy(file_path, saved, content, active)
        BlueprintFileStore._confirm_restore_copy(saved, active)
        BlueprintFileStore.rotate_backups(
            file_path,
            len(layout),
            source_path=claim_path,
            original_layout=layout,
            planned_hash=digest,
        )
        for path in (BlueprintFileStore.backup_path(file_path, 1), claim_path):
            if BlueprintFileStore.hash_file_if_regular(path) != digest:
                raise OSError("Restore backup verification failed")
        if BlueprintFileStore.hash_file_if_regular(file_path) != active or not os.path.samestat(
            staged_stat, os.lstat(file_path)
        ):
            raise OSError("Restored blueprint changed during rotation")
        return True

    @staticmethod
    def rotate_backups(
        file_path: str,
        max_backups: int,
        *,
        source_path: str | None = None,
        original_layout: list[bytes] | None = None,
        planned_hash: str | None = None,
    ) -> None:
        """Create and verify the newest backup, failing closed on integrity errors."""
        source_path = source_path or file_path
        if not os.path.isfile(source_path):
            if original_layout is not None:
                raise OSError("Restore claim unavailable for rotation")
            return

        # A restore plan authorizes changes only to the slots it captured.
        if original_layout is None:
            for _, stale_path in BlueprintFileStore._find_backup_files(
                file_path, min_version=max_backups + 1
            ):
                try:
                    os.remove(stale_path)
                except OSError as err:
                    _LOGGER.warning("Failed to remove stale backup %s: %s", stale_path, err)

        if max_backups <= 0:
            return

        # A landed rotation whose sync failed must not shift again:
        # recognize the verified newest backup and only retry the sync.
        newest_backup = BlueprintFileStore.backup_path(file_path, 1)
        active_hash = BlueprintFileStore.hash_file_if_regular(source_path)
        if planned_hash is not None and active_hash != planned_hash:
            raise OSError("Restore claim changed before staging")
        # Share the restore plan's token. Generic deletion recovery must never
        # relink a slot that replay has already treated as discarded.
        stem = os.path.splitext(source_path)[0]
        discard = stem + ".drop"
        if original_layout is not None:
            BlueprintFileStore._restore_displaced_slots(file_path, stem, max_backups, resuming=True)
        oldest = BlueprintFileStore.backup_path(file_path, max_backups)
        if (
            original_layout is not None
            and original_layout[-1] != b"-"
            and not BlueprintFileStore.path_is_absent(discard)
            and not BlueprintFileStore._discard_claim_guard(discard)
        ):
            BlueprintFileStore._discard_planned_backup(oldest, discard, original_layout[-1])
        if (
            active_hash is not None
            and (
                original_layout is None
                or BlueprintFileStore._backup_layout(file_path, max_backups, original_layout)[1:]
                == original_layout[:-1]
            )
            and active_hash
            == BlueprintFileStore._hash_regular_file(newest_backup, sync_if_hash=active_hash)
            and active_hash == BlueprintFileStore.hash_file_if_regular(source_path)
        ):
            return

        descriptor, backup_temp = BlueprintFileStore._new_temp_path(file_path)
        os.close(descriptor)
        try:
            shutil.copy2(source_path, backup_temp)
            with open(backup_temp, "rb") as file:
                os.fsync(file.fileno())
                synced_backup = os.fstat(file.fileno())
            expected_hash = BlueprintFileStore._hash_file(source_path)
            if planned_hash is not None and expected_hash != planned_hash:
                raise OSError("Restore claim changed during staging")
            if expected_hash != BlueprintFileStore._hash_file(backup_temp):
                raise OSError("Backup verification failed")

            # Replay only the remaining suffix of a restore rotation. A gap
            # alone cannot distinguish a partial shift from sparse history.
            remaining = max_backups
            linked_slot = None
            if original_layout is not None:
                # Staging can take long enough for an editor to replace a slot.
                current = BlueprintFileStore._backup_layout(file_path, max_backups, original_layout)
                state = original_layout.copy()
                while state != current:
                    if not remaining:
                        raise OSError("Backup layout changed during restore")
                    if remaining < max_backups:
                        state[remaining] = state[remaining - 1]
                        if state == current:
                            # Interrupted after link, before unlink. Complete
                            # this move without republishing its destination.
                            linked_slot = remaining
                            break
                    state[remaining - 1] = b"-"
                    remaining -= 1
            if remaining == max_backups:
                if original_layout is None:
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(oldest)
                elif original_layout[-1] != b"-":
                    BlueprintFileStore._claim_revision(oldest, discard)
                    BlueprintFileStore._discard_planned_backup(oldest, discard, original_layout[-1])
                remaining -= 1
            for version in range(remaining, 0, -1):
                source = BlueprintFileStore.backup_path(file_path, version)
                destination = BlueprintFileStore.backup_path(file_path, version + 1)
                if original_layout is None:
                    with contextlib.suppress(FileNotFoundError):
                        os.replace(source, destination)
                elif original_layout[version - 1] != b"-":
                    planned = original_layout[version - 1]
                    if version != linked_slot:
                        # Bind verification to the inode being published, even
                        # if an editor replaces the source during the link.
                        directory = os.path.dirname(source) or "."
                        with tempfile.TemporaryDirectory(dir=directory) as stage:
                            private = os.path.join(stage, "slot")
                            os.link(source, private, follow_symlinks=False)
                            BlueprintFileStore._verified_shift_slot(private, planned)
                            os.link(private, destination, follow_symlinks=False)
                    linked = BlueprintFileStore._verified_shift_slot(destination, planned)
                    if not os.path.samestat(os.lstat(source), linked):
                        raise OSError("Backup changed during restore shift")
                    # A public name can change even after the final lstat.
                    # Claim it before unlinking and keep the claim discoverable
                    # through the plan until the destination is durable.
                    shift = stem + f".s{version}"
                    BlueprintFileStore._claim_revision(source, shift)
                    try:
                        _sync_required_directory(os.path.dirname(source) or ".")
                        BlueprintFileStore._verified_shift_slot(shift, planned)
                        BlueprintFileStore._verified_shift_slot(destination, planned)
                        os.remove(shift)
                    except OSError:
                        BlueprintFileStore._restore_claimed_file(shift, source)
                        raise
                    # Do not reuse the source name until claim retirement is durable.
                    _sync_required_directory(os.path.dirname(source) or ".")
            if original_layout is None:
                os.replace(backup_temp, newest_backup)
            else:
                os.link(backup_temp, newest_backup)
            _sync_required_directory(os.path.dirname(file_path) or ".")
            if BlueprintFileStore.hash_file_if_regular(
                newest_backup
            ) != expected_hash or not os.path.samestat(synced_backup, os.lstat(newest_backup)):
                raise FileRevisionMismatchError("Backup changed during rotation")
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.remove(backup_temp)

    @staticmethod
    def install(
        file_path: str,
        content: str | bytes,
        max_backups: int,
        create_backup: bool,
        precondition: FileRevisionPrecondition | None = None,
        *,
        restoring: bool = False,
        commit_token: str | None = None,
    ) -> FileTransactionResult:
        """Atomically install content if the target still has the expected revision.

        Callers that publish metadata for the installed file must hold
        ``transaction(file_path)`` across this call and the publication.

        With an existing-file precondition the commit is a claim-link CAS:
        the current target is renamed aside, the claim is re-verified
        against the precondition, and the temp file is hard-linked into
        place, so a concurrent replacement or path edit cannot be
        overwritten unnoticed. The claim is re-verified again immediately
        before retirement; a mismatch there (for example an edit through
        a descriptor retained on the claimed inode after the first
        verification) preserves the claim for recovery and reports a
        committed-but-unverified outcome instead of discarding the
        edited bytes. A writer racing even that final check cannot be
        excluded with portable filesystem APIs. Without a precondition
        the replace is unconditional and only best-effort against
        non-cooperating writers.

        When ``commit_token`` is given, a durable receipt binding the
        token to the staged inode is synced before the commit link, so a
        later process can prove with ``confirm_commit_receipt`` that this
        attempt wrote the active file. Callers discard the receipt after
        they finalize the install.

        Raises:
            FileRevisionMismatchError: Pre-commit CAS rejection; the target
                is unchanged, although backup history may have rotated.
            FileReplacementVerificationError: The replacement committed but
                post-commit verification (including directory sync) failed.
        """
        BlueprintFileStore._validate_canonical_file_path(file_path)
        BlueprintFileStore._recover_orphaned_claims(file_path)
        if BlueprintFileStore._find_orphaned_claims(file_path):
            raise OSError(f"Unrecovered claim remains for '{file_path}'")
        if restoring and precondition is None:
            precondition = BlueprintFileStore.capture_precondition(file_path)
        temp_path, expected_hash = BlueprintFileStore._write_temp(file_path, content)
        committed = False
        claim_path: str | None = None
        plan_path: str | None = None
        plan_data = b""
        stale_slots: dict[str, os.stat_result] = {}
        try:
            staged_stat = os.lstat(temp_path)
            if BlueprintFileStore.hash_file_if_regular(temp_path) != expected_hash:
                raise OSError("Installed blueprint verification failed")
            if commit_token is not None:
                # Durable before commit: the link below publishes this inode,
                # so a crash afterwards still proves who wrote the file.
                BlueprintFileStore._write_commit_receipt(
                    file_path, commit_token, expected_hash, staged_stat
                )
            BlueprintFileStore._verify_current_revision(file_path, precondition)
            if precondition is not None and precondition.must_exist:
                # Retrying an already committed install must not rotate the
                # installed bytes over the sole pre-install rollback copy.
                if (
                    create_backup
                    and not restoring
                    and max_backups > 0
                    and precondition.content_hash == expected_hash
                ):
                    with contextlib.suppress(FileNotFoundError):
                        slot = os.lstat(BlueprintFileStore.backup_path(file_path, 1))
                        if stat.S_ISREG(slot.st_mode):
                            create_backup = False
                # Detect hard-link support before rotating backups or
                # renaming the target aside, so an unsupported filesystem
                # rejects the install with backup history untouched.
                BlueprintFileStore._ensure_hard_link_support(
                    temp_path,
                    os.path.dirname(file_path) or ".",
                    check_symlink=create_backup and not restoring,
                )
                if restoring and create_backup and max_backups > 0:
                    # Restore sidecars share the temporary file's token.
                    stem = os.path.splitext(os.path.basename(temp_path))[0]
                    limit = BlueprintFileStore._name_limit(os.path.dirname(file_path) or ".")
                    if len(os.fsencode(stem)) + max(len(f".r{max_backups}"), len(".plan")) > limit:
                        raise OSError(f"Blueprint file name too long for restore: {file_path}")
                else:
                    BlueprintFileStore._claim_format(file_path)
            if (
                create_backup
                and not restoring
                and (precondition is None or precondition.must_exist)
            ):
                BlueprintFileStore.rotate_backups(file_path, max_backups)
            BlueprintFileStore._verify_current_revision(file_path, precondition)
            if (
                precondition is not None
                and precondition.must_exist
                and create_backup
                and not restoring
                and max_backups > 0
            ):
                # Rotation may have observed an intervening revision
                # even if the active path now matches the review again.
                # A sync failure rejects the install as a storage error;
                # only a digest or identity mismatch is a revision change.
                backup_digest = precondition.content_hash
                if not backup_digest:
                    raise FileRevisionMismatchError("Could not confirm rotated backup")
                BlueprintFileStore._confirm_backup_commit(
                    BlueprintFileStore.backup_path(file_path, 1), backup_digest
                )
            if precondition is not None and precondition.must_exist:
                if restoring and create_backup and max_backups > 0:
                    # Pair the prior bytes with the temporary replacement by token.
                    candidate_claim = os.path.splitext(temp_path)[0] + f".r{max_backups}"
                    if BlueprintFileStore._parse_claim_target_name(
                        os.path.basename(candidate_claim)
                    ) != os.path.basename(file_path) or not BlueprintFileStore.path_is_absent(
                        candidate_claim
                    ):
                        raise OSError("Could not allocate restore claim")
                    layout = BlueprintFileStore._backup_layout(file_path, max_backups)
                    plan_stem = os.path.splitext(temp_path)[0]
                    for version, planned in enumerate(layout[:-1], 1):
                        if not BlueprintFileStore.path_is_absent(plan_stem + f".s{version}"):
                            raise OSError("Could not allocate restore shift claim")
                        if planned != b"-":
                            BlueprintFileStore._probe_restore_shift(
                                BlueprintFileStore.backup_path(file_path, version), planned
                            )
                    # The discard sidecar fits wherever the .plan fits.
                    if not BlueprintFileStore.path_is_absent(plan_stem + ".drop"):
                        raise OSError("Could not allocate restore discard claim")
                    # Only prune pre-existing excess slots on a successful
                    # restore, never during replay of an interrupted plan.
                    for _, stale in BlueprintFileStore._find_backup_files(
                        file_path, min_version=max_backups + 1
                    ):
                        with contextlib.suppress(OSError):
                            stale_slots[stale] = os.lstat(stale)
                    previous = (precondition.content_hash or "").encode()
                    candidate_plan = plan_stem + ".plan"
                    plan_data = b"\n".join([expected_hash.encode(), previous, *layout])
                    with open(candidate_plan, "xb") as plan:
                        plan_path = candidate_plan
                        plan.write(plan_data)
                        plan.flush()
                        os.fsync(plan.fileno())
                    _sync_required_directory(os.path.dirname(file_path) or ".")
                else:
                    candidate_claim = BlueprintFileStore._claim_revision_path(file_path)
                try:
                    BlueprintFileStore._claim_revision(file_path, candidate_claim)
                except FileNotFoundError as err:
                    raise FileRevisionMismatchError(
                        "Blueprint was deleted after the operation was prepared"
                    ) from err
                # Only a landed rename counts as an owned claim for rollback.
                claim_path = candidate_claim
                BlueprintFileStore._verify_current_revision(claim_path, precondition)
                try:
                    os.link(temp_path, file_path)
                except FileExistsError as err:
                    raise FileRevisionMismatchError(
                        "Blueprint was created after the operation was prepared"
                    ) from err
                committed = True
                # Retirement must confirm; changed claim bytes stay for recovery.
                try:
                    _sync_required_directory(os.path.dirname(file_path) or ".")
                    BlueprintFileStore._verify_current_revision(claim_path, precondition)
                    if BlueprintFileStore.hash_file_if_regular(
                        file_path
                    ) != expected_hash or not os.path.samestat(staged_stat, os.lstat(file_path)):
                        raise OSError("Active blueprint changed before claim retirement")
                    if restoring and create_backup:
                        # Keep every selectable slot intact until the restored
                        # file is durable. The claim still owns the prior bytes.
                        if plan_path:
                            if not BlueprintFileStore._rotate_restore(
                                file_path, claim_path, max_backups, staged_stat
                            ):
                                raise OSError("Active blueprint changed before rotation")
                        else:
                            BlueprintFileStore.rotate_backups(
                                file_path, max_backups, source_path=claim_path
                            )
                            BlueprintFileStore._verify_current_revision(claim_path, precondition)
                    os.remove(claim_path)
                    _sync_required_directory(os.path.dirname(file_path) or ".")
                except FileRevisionMismatchError as err:
                    raise FileReplacementVerificationError(
                        f"Blueprint replacement committed but verification failed: {err}; "
                        "claim preserved for recovery"
                    ) from err
                except OSError as err:
                    raise FileReplacementVerificationError(
                        "Blueprint replacement committed but claim retirement was not confirmed"
                    ) from err
                claim_path = None
            elif precondition is not None:
                BlueprintFileStore._ensure_hard_link_support(
                    temp_path, os.path.dirname(file_path) or "."
                )
                try:
                    os.link(temp_path, file_path)
                except FileExistsError as err:
                    raise FileRevisionMismatchError(
                        "Blueprint was created after the operation was prepared"
                    ) from err
                committed = True
            else:
                # Without a precondition, a newly created target may be replaced here.
                os.replace(temp_path, file_path)
                committed = True
            try:
                _sync_required_directory(os.path.dirname(file_path))
            except OSError as err:
                raise FileReplacementVerificationError(
                    "Blueprint replacement committed but directory sync failed"
                ) from err

            def _verify_active() -> None:
                """Require the installed inode and bytes through the last cleanup handoff."""
                try:
                    current_hash = BlueprintFileStore.hash_file_if_regular(file_path)
                    if current_hash != expected_hash or not os.path.samestat(
                        staged_stat, os.lstat(file_path)
                    ):
                        raise OSError("Installed blueprint revision changed after commit")
                except OSError as err:
                    raise FileReplacementVerificationError(
                        "Blueprint replacement committed but could not be verified"
                    ) from err

            _verify_active()
            pruned = False
            for stale, original in stale_slots.items():
                try:
                    expected = BlueprintFileStore._backup_record(stale, original)
                    current = BlueprintFileStore._file_identity(os.lstat(stale))
                    if current != BlueprintFileStore._file_identity(original):
                        continue
                    if stat.S_ISLNK(original.st_mode):
                        claim = BlueprintFileStore._backup_link_claim(
                            stale, "symlink:" + os.readlink(stale)
                        )
                    else:
                        claim = BlueprintFileStore._claim_revision_path(stale)
                    BlueprintFileStore._claim_revision(stale, claim)
                    BlueprintFileStore._discard_planned_backup(stale, claim, expected)
                    pruned = True
                except OSError as err:
                    _LOGGER.warning("Failed to remove stale backup %s: %s", stale, err)
            if pruned:
                try:
                    _sync_required_directory(os.path.dirname(file_path))
                except OSError as err:
                    _LOGGER.warning("Backup cleanup unconfirmed for %s: %s", file_path, err)
            backups_count = BlueprintFileStore.count_backups(file_path, max_backups)
            if stale_slots:
                _verify_active()
            if plan_path:
                try:
                    os.remove(os.path.splitext(plan_path)[0] + ".rev")
                except OSError as err:
                    _LOGGER.warning("Failed to remove restore copy for %s: %s", file_path, err)
        except Exception as err:
            # Uncommitted claim: put the claimed revision back (never
            # overwriting a newer active file) before propagating. If the
            # rollback cannot confirm durability, report it as incomplete.
            # A different inode means a newer occupant won, not that our
            # rollback linked the claim and then failed to sync it.
            if claim_path is not None and not committed:
                restored = BlueprintFileStore._restore_claimed_file(claim_path, file_path)
                if not restored:
                    try:
                        newer_occupant = not os.path.samestat(
                            os.lstat(file_path), os.lstat(claim_path)
                        )
                    except OSError:
                        newer_occupant = False
                    if not newer_occupant:
                        raise FileClaimRollbackIncompleteError(
                            "Blueprint install rollback was incomplete; "
                            "the claimed revision is preserved for recovery"
                        ) from err
            raise
        finally:
            if commit_token is not None and not committed:
                # Nothing landed; the attempt's receipt must not outlive it.
                with contextlib.suppress(OSError):
                    os.remove(BlueprintFileStore._commit_receipt_path(file_path))
            try:
                # Keep the inode witness until interrupted rotation can resume.
                if not (
                    committed
                    and restoring
                    and claim_path is not None
                    and not BlueprintFileStore.path_is_absent(claim_path)
                ):
                    # A late verification failure can leave only the independent
                    # copy after the claim is gone. Keep its identifying plan.
                    if plan_path and BlueprintFileStore.path_is_absent(
                        os.path.splitext(plan_path)[0] + ".rev"
                    ):
                        with contextlib.suppress(FileNotFoundError):
                            os.remove(plan_path)
                    os.remove(temp_path)
            except FileNotFoundError:
                pass
            except OSError as err:
                _LOGGER.warning(
                    "Failed to remove temporary blueprint file %s (%s): %s",
                    temp_path,
                    "after commit" if committed else "during rollback",
                    err,
                )
        try:
            _verify_active()
        except FileReplacementVerificationError:
            if plan_path:
                # Cleanup itself can race an editor. Republish the original
                # restore bytes and their plan, never the edited inode.
                saved = os.path.splitext(plan_path)[0] + ".rev"
                try:
                    if BlueprintFileStore.path_is_absent(saved):
                        BlueprintFileStore._save_restore_copy(
                            file_path, saved, content, expected_hash
                        )
                        if BlueprintFileStore.path_is_absent(plan_path):
                            with open(plan_path, "xb") as plan:
                                plan.write(plan_data)
                                plan.flush()
                                os.fsync(plan.fileno())
                        _sync_required_directory(os.path.dirname(file_path) or ".")
                except OSError:
                    _LOGGER.exception("Failed to preserve restored bytes for %s", file_path)
            raise
        return FileTransactionResult(content_hash=expected_hash, backups_count=backups_count)
