class ModelError(RuntimeError):
    """An extractor could not produce a valid report."""


class AssetSelectionRequired(ValueError):
    """An asset must be selected from the current room and type."""


class StorageError(RuntimeError):
    """A persistence adapter failed; callers need not know its database type."""


class AccessDenied(PermissionError):
    """The authenticated account cannot access this resource."""


class AuthenticationRequired(PermissionError):
    """The session is missing, expired, or belongs to another portal."""


class InvalidCredentials(ValueError):
    pass


class LoginThrottled(ValueError):
    pass
