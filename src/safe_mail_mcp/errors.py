"""Errors shared by every mail provider (the server turns them into readable tool errors)."""


class AuthRequired(RuntimeError):
    """The provider's sign-in is missing or expired; the message says which command to run."""


class SyncBusy(RuntimeError):
    """Another sync of the same account is running."""
