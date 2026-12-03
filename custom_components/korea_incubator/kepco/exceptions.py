class KepcoApiError(Exception):
    """Base exception for KEPCO API errors."""


class KepcoAuthError(KepcoApiError):
    """Exception for KEPCO authentication errors."""
