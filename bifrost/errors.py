"""Domain exceptions used across the Bifrost CLI."""

from __future__ import annotations


class BifrostError(Exception):
    """Base exception for all domain-level Bifrost errors."""


class ConfigError(BifrostError):
    """Raised when configuration is missing or invalid."""


class ConfigPermissionError(ConfigError):
    """Raised when the configuration file has unsafe permissions."""


class ApiError(BifrostError):
    """Raised for non-auth API failures."""

    def __init__(self, message: str, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status

    @property
    def endpoint_missing(self) -> bool:
        """True when the route itself does not exist on the server.

        A missing route answers with FastAPI's bare ``{"detail":"Not Found"}``. RomM 5.5 also
        answers 404 when a device-bound token names another device, which is not a missing
        route and must not be mistaken for one.
        """
        if self.http_status == 405:
            return True
        return self.http_status == 404 and str(self).rstrip().endswith('{"detail":"Not Found"}')


class AuthenticationError(BifrostError):
    """Raised when RomM API authentication fails."""


class NetworkError(BifrostError):
    """Raised when the API cannot be reached."""
