class StreamRecorderError(Exception):
    """Base exception for all Stream Recorder project errors."""

    pass


class ConfigError(StreamRecorderError):
    """Configuration validation errors (settings, missing values)."""

    pass


class RecordingError(StreamRecorderError):
    """Recording process errors (streamlink failure, FFmpeg issues)."""

    pass


class ExtractorError(StreamRecorderError):
    """Stream extractor / platform API errors."""

    pass


class NotLiveError(ExtractorError):
    """Stream is not live / OPEN state (FSM oneShot 전용)."""

    pass


class CookieError(StreamRecorderError):
    """Cookie / authentication-related errors."""

    pass


class StorageError(StreamRecorderError):
    """Disk / storage related errors (space, permissions)."""

    pass


__all__ = [
    "StreamRecorderError",
    "ConfigError",
    "RecordingError",
    "ExtractorError",
    "NotLiveError",
    "CookieError",
    "StorageError",
]
