"""agent-voice-input: Context-aware voice input for CLI coding agents and desktop apps."""

__version__ = "0.27.16"

# Zero-import shared IPC & shutdown budget constants (Python 3.0-safe for _entry.py fast path).
FAST_IPC_TIMEOUTS = {
    "toggle": 20.0,
    "cancel": 8.0,
}
DAEMON_CLOSE_BUDGET_SEC = 12.0
DAEMON_STOP_GRACEFUL_EXTRA_SEC = 3.0
DAEMON_STOP_GRACEFUL_TIMEOUT_SEC = DAEMON_CLOSE_BUDGET_SEC + DAEMON_STOP_GRACEFUL_EXTRA_SEC
DAEMON_STOP_TERM_TIMEOUT_SEC = 3.0

__all__ = [
    "DAEMON_CLOSE_BUDGET_SEC",
    "DAEMON_STOP_GRACEFUL_EXTRA_SEC",
    "DAEMON_STOP_GRACEFUL_TIMEOUT_SEC",
    "DAEMON_STOP_TERM_TIMEOUT_SEC",
    "FAST_IPC_TIMEOUTS",
    "__version__",
]
