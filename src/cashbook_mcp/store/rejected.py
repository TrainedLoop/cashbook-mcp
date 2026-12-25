"""The error every local write path raises for a call it refuses."""


class Rejected(Exception):
    """A rejected call; `code` is machine-readable and `details` carries the facts the agent needs."""

    def __init__(self, code: str, message: str, **details) -> None:
        super().__init__(message)
        self.code = code
        self.details = details
