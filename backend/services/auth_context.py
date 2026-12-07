"""Async-safe authentication context & BOLA resolution for LangGraph tools."""

from contextvars import ContextVar, Token
from typing import Optional, Tuple

_current_auth_patient_uid: ContextVar[Optional[str]] = ContextVar(
    "current_auth_patient_uid", default=None
)


def set_current_auth_uid(patient_uid: Optional[str]) -> Token:
    """Bind the cryptographically verified patient UID to the active async/thread context."""
    clean = (patient_uid or "").strip() or None
    return _current_auth_patient_uid.set(clean)


def get_current_auth_uid() -> Optional[str]:
    """Read the verified patient UID from the active request context."""
    return _current_auth_patient_uid.get()


def reset_current_auth_uid(token: Token) -> None:
    """Reset the request-scoped auth context variable."""
    try:
        _current_auth_patient_uid.reset(token)
    except Exception:
        pass


def resolve_tool_patient_uid(
    state: Optional[dict], requested_patient_id: str = ""
) -> Tuple[Optional[str], Optional[str]]:
    """
    Resolve the effective authenticated patient UID for a tool call while enforcing BOLA.

    - Reads verified UID from LangGraph injected state first, falling back to the
      request-scoped ContextVar (guaranteeing auth even if InjectedState is omitted).
    - If the LLM omits patient_id or passes a non-UID string (like a name or 'self'),
      automatically binds to the verified session UID.
    - If an explicit 'pat-...' UID is passed that belongs to a DIFFERENT patient,
      strictly rejects the call (BOLA protection).
    """
    state_uid = None
    if isinstance(state, dict):
        state_uid = state.get("authenticated_patient_uid")

    auth_uid = (state_uid or get_current_auth_uid() or "").strip() or None
    if not auth_uid:
        return None, "I'm sorry, but you must be signed in to perform this action."

    req_clean = (requested_patient_id or "").strip()
    if req_clean and req_clean.lower().startswith("pat-") and req_clean != auth_uid:
        return (
            None,
            "I'm sorry, but you are not authorized to access or modify another patient's records.",
        )

    return auth_uid, None
