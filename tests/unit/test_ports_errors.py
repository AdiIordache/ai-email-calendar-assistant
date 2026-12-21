"""The error classes the retry, breaker and failover layers rely on."""

from assistant.ports import (
    ContentRefusedError,
    EndpointUnavailableError,
    NotFoundError,
    PermanentError,
    TransientError,
)


def test_class_relations() -> None:
    assert issubclass(EndpointUnavailableError, TransientError)
    assert issubclass(ContentRefusedError, PermanentError)
    assert issubclass(NotFoundError, PermanentError)
    assert not issubclass(TransientError, PermanentError)


def test_retry_after_is_optional_and_kept() -> None:
    assert TransientError("rate limited").retry_after_seconds is None
    error = TransientError("rate limited", retry_after_seconds=12.5)
    assert error.retry_after_seconds == 12.5
    assert str(error) == "rate limited"
    assert EndpointUnavailableError("key rejected").retry_after_seconds is None
