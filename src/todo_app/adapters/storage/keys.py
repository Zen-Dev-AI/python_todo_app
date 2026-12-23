"""The rule for storage keys, the same for every backend."""

from pathlib import PurePosixPath


def checked_key(key: str) -> PurePosixPath:
    """``key`` as a relative path. Raises ``ValueError`` if it could escape the root.

    Keys come from our own code, but refuse "../../etc/passwd" anyway.
    """
    relative = PurePosixPath(key)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"invalid storage key {key!r}")
    return relative
