"""Domain errors raised inside store mutations and mapped to HTTP by the routes."""


class DomainError(Exception):
    """Base class for expected, client-visible failures."""


class Conflict(DomainError):
    """The request clashes with persisted state (mapped to HTTP 409)."""


class NotFound(DomainError):
    """The confirmation code is unknown (mapped to HTTP 404)."""


class Unauthorized(DomainError):
    """The supplied acknowledgement secret does not match (mapped to HTTP 401)."""
