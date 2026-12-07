"""Custom exceptions for Blueprints Updater."""

from homeassistant.exceptions import HomeAssistantError

__all__ = [
    "BlueprintFetchPolicyError",
    "BlueprintRefreshObsoleteError",
    "BlueprintRestoreValidationError",
    "FileBackupNamespaceConflictError",
    "FileClaimRollbackIncompleteError",
    "FileDeletionSyncError",
    "FileReplacementVerificationError",
    "FileRevisionMismatchError",
]


class BlueprintFetchPolicyError(HomeAssistantError):
    """A deterministic remote-content policy failure that must not be retried."""


class BlueprintRefreshObsoleteError(HomeAssistantError):
    """Raised when background refresh work no longer owns its scan result."""


class BlueprintRestoreValidationError(HomeAssistantError):
    """Expected restore validation failure with a localized result contract."""

    def __init__(self, translation_key: str, **translation_kwargs: str) -> None:
        """Initialize a restore validation failure."""
        super().__init__(translation_key)
        self.result_translation_key = translation_key
        self.translation_kwargs = translation_kwargs


class FileDeletionSyncError(OSError):
    """Deletion claims were unlinked, but the final deletion could not be confirmed."""


class FileRevisionMismatchError(OSError):
    """The target file no longer matches the caller's expected revision."""


class FileBackupNamespaceConflictError(FileRevisionMismatchError):
    """A new backup appeared before any reviewed claims were retired."""


class FileReplacementVerificationError(OSError):
    """A file replacement committed but could not be verified afterwards.

    Sibling of :class:`FileRevisionMismatchError`, not a subclass: a mismatch
    means nothing was committed to the target, while this error means an
    ``os.replace``/link commit already happened and must be treated as
    committed-but-unverified by callers. Note that "committed" describes
    the replace operation, not the destination's current state:
    verification may fail because the destination was deleted or replaced
    by a third party afterwards. Callers must reconcile the current file
    and must not assume the installed bytes are still present.
    """

    committed = True


class FileClaimRollbackIncompleteError(OSError):
    """Rollback could not restore the claimed revision after a failed commit.

    The candidate never landed at the active path, so ``committed`` stays
    False: callers must not revive the replacement, but the preserved
    claim remains the recovery source for the prior revision.
    """

    committed = False
