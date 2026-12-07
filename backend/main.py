"""MedCare RAG Chatbot — FastAPI entry point."""

import os
import sys
import uuid
import time
import asyncio
import jwt
import json
from typing import Optional, Dict, Any, List
from datetime import datetime, timedelta
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Depends, Form, Request, Response, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse, JSONResponse
from pydantic import BaseModel
from langchain_core.messages import HumanMessage

# Ensure the backend package is importable
BACKEND_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND_DIR))

from config import settings
from database.connection import init_db, get_db
from database.setup import seed_database
from knowledge.ingest import ingest_documents
from agent.graph import build_graph
from database.models import Patient
from database.encrypt import encrypt_value, decrypt_value
from database.audit import log_audit_event
from services.otp_service import (
    check_ip_lockout, increment_ip_failed_attempt, clear_ip_attempts,
    check_account_lockout, increment_account_failed_attempt, clear_account_attempts,
    create_and_send_patient_otp, verify_patient_otp
)

# JWT Config
_jwt_fallback = "medcare-secure-jwt-secret-key-2026"
if settings.ENV == "production" and not os.getenv("JWT_SECRET"):
    print("WARNING: JWT_SECRET environment variable is not set in production! Using fallback JWT secret.")
JWT_SECRET = os.getenv("JWT_SECRET") or _jwt_fallback
if JWT_SECRET == _jwt_fallback:
    print("WARNING: Using fallback JWT secret. Set JWT_SECRET env var for production.")
JWT_ALGORITHM = "HS256"

# ── Global agent instance ─────────────────────────────────────────────
agent_graph = None


# ── Helper for Lazy Agent Graph Compilation (Serverless-Safe) ────────
_agent_build_lock = None

def get_agent_build_lock():
    global _agent_build_lock
    if _agent_build_lock is None:
        _agent_build_lock = asyncio.Lock()
    return _agent_build_lock

async def get_or_build_agent_graph():
    global agent_graph
    if agent_graph is not None:
        return agent_graph
    async with get_agent_build_lock():
        if agent_graph is None:
            print("[SERVERLESS] Compiling LangGraph agent graph on demand...")
            try:
                ingest_documents()
            except Exception as e:
                print(f"[RAG WARNING] Knowledge base ingest warning: {e}")
            agent_graph = await build_graph()
            print("[SERVERLESS] Agent graph ready.")
    return agent_graph


# ── Lifespan (startup / shutdown) ─────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    global agent_graph

    print("=" * 60)
    print("  MedCare RAG Chatbot — Starting up …")
    print("=" * 60)

    is_serverless = bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
    if is_serverless:
        print("[SERVERLESS] Serverless environment detected — instant cold-start enabled.")
        print("[SERVERLESS] Deferring DB setup, knowledge base, and agent graph to lazy-load on demand.\n")
    else:
        # 1. Database (Persistent Storage for All Patients & Appointments)
        print("\n[1/3] Initialising database …")
        try:
            init_db()
            db = get_db()
            seed_database(db)
            db.close()
            print("[1/3] Database tables ensured & patient data preserved.\n")
        except Exception as e:
            print(f"[DB WARNING] Database setup warning: {e}\n")

        # 2. Knowledge base
        print("[2/3] Ingesting knowledge base …")
        try:
            ingest_documents()
            print("[2/3] Knowledge base ready.\n")
        except Exception as e:
            print(f"[RAG WARNING] Knowledge base error: {e}\n")

        # 3. LangGraph agent
        print("[3/3] Building LangGraph agent …")
        try:
            agent_graph = await build_graph()
            print("[3/3] Agent ready.\n")
        except Exception as e:
            print(f"[AGENT ERROR] Agent build error: {e}\n")

    print("=" * 60)
    print("  MedCare RAG Chatbot — Ready!")
    print("  Open  http://localhost:8000  in your browser")
    print("=" * 60)

    yield
    print("\nShutting down …")


# ── FastAPI app ───────────────────────────────────────────────────────
app = FastAPI(
    title="MedCare RAG Chatbot",
    description="Healthcare Agentic RAG Chatbot powered by LangGraph",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1|.*\.vercel\.app)(:\d+)?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    import traceback
    print(f"[UNHANDLED EXCEPTION] {request.method} {request.url.path}: {exc}")
    traceback.print_exc()
    return JSONResponse(
        status_code=500,
        content={
            "error": "Internal Server Error",
            "detail": str(exc),
            "path": request.url.path
        }
    )


# ── Token Management Helpers ──────────────────────────────────────────
def _is_secure_request(request: Optional[Request] = None) -> bool:
    """Determine whether cookies should carry the Secure attribute."""
    if settings.COOKIE_SECURE or os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"):
        return True
    if request is not None:
        fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").lower()
        if fwd_proto == "https" or str(request.url.scheme).lower() == "https":
            return True
    return False


def create_tokens(patient_uid: str):
    """Generate short-lived access token and longer-lived refresh token."""
    access_exp = datetime.utcnow() + timedelta(minutes=60)
    access_payload = {"sub": patient_uid, "exp": access_exp, "type": "access"}
    access_token = jwt.encode(access_payload, JWT_SECRET, algorithm=JWT_ALGORITHM)

    refresh_exp = datetime.utcnow() + timedelta(days=7)
    refresh_payload = {"sub": patient_uid, "exp": refresh_exp, "type": "refresh"}
    refresh_token = jwt.encode(refresh_payload, JWT_SECRET, algorithm=JWT_ALGORITHM)

    return access_token, refresh_token


def _extract_bearer_token(request: Request) -> Optional[str]:
    """Extract a Bearer JWT from the Authorization header if present."""
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        tok = auth_header[7:].strip()
        if tok and tok.lower() not in ("null", "undefined", "none"):
            return tok
    return None


def get_authenticated_patient_uid_with_source(
    request: Request, response: Optional[Response] = None
) -> tuple[Optional[str], str]:
    """Retrieve verified patient UID from Authorization Bearer header or HttpOnly cookies."""
    # 1. Check Authorization: Bearer <token> header (resilient across WebViews/Strict-cookie browsers)
    bearer_token = _extract_bearer_token(request)
    if bearer_token:
        try:
            payload = jwt.decode(bearer_token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            tok_type = payload.get("type")
            sub = payload.get("sub")
            if sub and tok_type == "access":
                if response is not None and not request.cookies.get("AccessToken"):
                    new_access, new_refresh = create_tokens(sub)
                    set_jwt_cookies(response, new_access, new_refresh, request)
                return sub, "bearer_access"
            if sub and tok_type == "refresh":
                if response is not None:
                    new_access, new_refresh = create_tokens(sub)
                    set_jwt_cookies(response, new_access, new_refresh, request)
                return sub, "bearer_refresh"
        except jwt.ExpiredSignatureError:
            pass
        except Exception as e:
            print(f"[AUTH WARNING] Bearer JWT decode failed: {type(e).__name__}")

    # 2. Check HttpOnly AccessToken cookie
    access_token = request.cookies.get("AccessToken")
    if access_token:
        try:
            payload = jwt.decode(access_token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            if payload.get("type") == "access" and payload.get("sub"):
                return payload.get("sub"), "cookie_access"
        except jwt.ExpiredSignatureError:
            pass
        except Exception as e:
            print(f"[AUTH WARNING] AccessToken cookie decode failed: {type(e).__name__}")

    # 3. Fallback to HttpOnly RefreshToken cookie (or X-Refresh-Token header) for silent renewal
    refresh_token = request.cookies.get("RefreshToken") or (request.headers.get("X-Refresh-Token") or "").strip()
    if refresh_token:
        try:
            payload = jwt.decode(refresh_token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            if payload.get("type") == "refresh" and payload.get("sub"):
                sub = payload.get("sub")
                if response is not None:
                    new_access, new_refresh = create_tokens(sub)
                    set_jwt_cookies(response, new_access, new_refresh, request)
                return sub, "refresh_renew"
        except Exception as e:
            print(f"[AUTH WARNING] RefreshToken decode failed: {type(e).__name__}")

    return None, "none"


def get_authenticated_patient_uid(request: Request, response: Optional[Response] = None) -> str | None:
    """Retrieve verified patient UID from Bearer header or AccessToken/RefreshToken cookies."""
    uid, _ = get_authenticated_patient_uid_with_source(request, response)
    return uid


def create_profile_selection_token(verified_phone: str) -> str:
    """Create a short-lived signed JWT proving ownership of a verified mobile number for multi-profile selection."""
    exp = datetime.utcnow() + timedelta(minutes=10)
    payload = {"sub": verified_phone, "exp": exp, "type": "profile_select"}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def set_profile_selection_cookie(response: Response, token: str, request: Optional[Request] = None):
    """Set short-lived HttpOnly cookie authorizing selection of family profiles under the verified phone."""
    response.set_cookie(
        key="ProfileSelectionToken",
        value=token,
        httponly=True,
        secure=_is_secure_request(request),
        samesite="lax",
        path="/",
        max_age=600  # 10 minutes
    )


def get_verified_selection_phone(request: Request, db) -> Optional[str]:
    """Extract the verified phone number from ProfileSelectionToken header/cookie (or active authenticated session)."""
    candidates = [
        (request.headers.get("X-Profile-Selection-Token") or "").strip(),
        request.cookies.get("ProfileSelectionToken") or "",
        _extract_bearer_token(request) or "",
    ]
    for sel_token in candidates:
        if sel_token:
            try:
                payload = jwt.decode(sel_token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
                if payload.get("type") == "profile_select" and payload.get("sub"):
                    return normalize_phone_number(str(payload["sub"]))
            except Exception:
                pass

    # Also allow switching between family profiles if already signed into a profile with that phone
    auth_uid = get_authenticated_patient_uid(request)
    if auth_uid:
        from services.serverless_store import rehydrate_patient_by_uid
        current_pat = rehydrate_patient_by_uid(db, auth_uid)
        if current_pat and current_pat.phone:
            return normalize_phone_number(decrypt_value(current_pat.phone))
    return None


def set_jwt_cookies(response: Response, access_token: str, refresh_token: str, request: Optional[Request] = None):
    """Set access and refresh tokens in HttpOnly, SameSite=Lax cookies."""
    _secure = _is_secure_request(request)
    response.set_cookie(
        key="AccessToken",
        value=access_token,
        httponly=True,
        secure=_secure,
        samesite="lax",
        path="/",
        max_age=3600  # 60 minutes
    )
    response.set_cookie(
        key="RefreshToken",
        value=refresh_token,
        httponly=True,
        secure=_secure,
        samesite="lax",
        path="/",
        max_age=604800  # 7 days
    )


# ── Pydantic models ──────────────────────────────────────────────────
class ChatRequest(BaseModel):
    message: str
    session_id: str = ""


class ChatResponse(BaseModel):
    response: str
    session_id: str
    patient_id: str = ""
    patient_name: str = ""


class RegisterRequest(BaseModel):
    name: str
    dob: Optional[str] = ""  # YYYY-MM-DD (Optional)
    phone: str


class LoginRequest(BaseModel):
    patient_uid: str
    dob: str  # YYYY-MM-DD
    phone: str


class OTPVerifyRequest(BaseModel):
    patient_uid: str
    otp: str


class TelegramAuthInitiateRequest(BaseModel):
    flow: str  # "register" or "login"
    name: Optional[str] = ""
    dob: Optional[str] = ""
    phone: str
    patient_uid: Optional[str] = ""


class SelectProfileRequest(BaseModel):
    patient_uid: str


class TelegramAuthVerifyRequest(BaseModel):
    auth_session_id: str
    otp: str
    name: Optional[str] = ""
    dob: Optional[str] = ""
    phone: Optional[str] = ""
    patient_uid: Optional[str] = ""


# ── API routes ────────────────────────────────────────────────────────
@app.post("/api/chat")
async def chat(request: ChatRequest, req_raw: Request, response: Response):
    """Main conversational endpoint serving token-by-token streaming events."""
    global agent_graph
    from langchain_core.messages import AIMessage
    from services.auth_context import set_current_auth_uid, reset_current_auth_uid
    from services.serverless_store import (
        rehydrate_patient_by_uid,
        load_chat_history_from_redis,
        save_chat_turn_to_redis,
    )

    response.headers["Cache-Control"] = "no-store"

    active_graph = await get_or_build_agent_graph()
    if active_graph is None:
        raise HTTPException(status_code=503, detail="Agent not initialised yet.")

    if not request.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    session_id = request.session_id or str(uuid.uuid4())
    req_id = str(uuid.uuid4())
    auth_uid, auth_source = get_authenticated_patient_uid_with_source(req_raw, response)
    scoped_thread_id = f"{auth_uid or 'guest'}:{session_id}"
    client_ip = req_raw.client.host if req_raw.client else "unknown"

    # Ensure authenticated patient exists on ephemeral serverless DB worker
    if auth_uid:
        _db_check = get_db()
        try:
            rehydrate_patient_by_uid(_db_check, auth_uid)
        except Exception as _re:
            print(f"[CHAT REHYDRATE WARNING] {_re}")
        finally:
            _db_check.close()

    log_audit_event(
        request_id=req_id,
        action="CHAT_QUERY",
        status="SUCCESS",
        patient_uid=auth_uid,
        ip_address=client_ip,
        user_agent=req_raw.headers.get("User-Agent"),
        details=f"Chat query (auth={auth_source}): '{request.message[:30]}...'"
    )

    def _extract_text_content(val) -> str:
        if not val:
            return ""
        if isinstance(val, str):
            return val
        if isinstance(val, list):
            parts = []
            for block in val:
                if isinstance(block, dict):
                    parts.append(str(block.get("text", "")))
                else:
                    parts.append(str(block))
            return "".join(parts)
        return str(val)

    async def event_generator():
        auth_ctx_token = set_current_auth_uid(auth_uid)
        config = {
            "configurable": {"thread_id": scoped_thread_id},
            "recursion_limit": 25
        }
        user_message = request.message
        t_request_start = time.perf_counter()
        t_first_token = None

        try:
            # Yield initial metadata
            yield f"data: {json.dumps({'type': 'session', 'session_id': session_id, 'patient_id': auth_uid or '', 'auth_source': auth_source})}\n\n"

            # ── 0. Semantic Cache Fast-Path (<10ms) ───────────────────
            from knowledge.cache import get_response_cache, set_response_cache
            cached_resp = get_response_cache(user_message, patient_uid=auth_uid or "guest")
            if cached_resp:
                t_first_token = time.perf_counter()
                ttft_ms = (t_first_token - t_request_start) * 1000
                print(f"[PERF CACHE] Instant Cache HIT ({ttft_ms:.1f}ms) for query: '{user_message}'")
                yield f"data: {json.dumps({'type': 'content', 'text': cached_resp})}\n\n"
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
                return

            # ── Real-time streaming with keepalive & timeout ─────────
            run_text_buffer = []
            accumulated_full_text = []
            tool_runs_completed = 0
            MAX_TOOL_ROUNDS = 6
            REQUEST_TIMEOUT_SECONDS = 90
            tools_have_run = False
            is_tool_call_turn = False
            turn_streamed = False

            # Intent classification check to stream zero-tool queries immediately
            from agent.intent_classifier import classify_intent
            classified_info = classify_intent(user_message)
            zero_tool_intents = ("CHITCHAT", "OUT_OF_DOMAIN", "HOSPITAL_INFO")
            if not auth_uid:
                zero_tool_intents = ("CHITCHAT", "DIRECT_ACTION", "OUT_OF_DOMAIN", "HOSPITAL_INFO")
            zero_tool_intent = classified_info.get("intent") in zero_tool_intents

            # Rehydrate prior conversation turns from Redis if MemorySaver is cold on serverless
            input_messages = []
            is_serverless_env = bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
            if is_serverless_env:
                try:
                    existing_snap = await active_graph.aget_state(config)
                    existing_msgs = (existing_snap.values or {}).get("messages", []) if existing_snap else []
                    if not existing_msgs:
                        prior_turns = load_chat_history_from_redis(scoped_thread_id)
                        for turn in prior_turns:
                            role = turn.get("role")
                            content = turn.get("content", "")
                            if role == "user" and content:
                                input_messages.append(HumanMessage(content=content))
                            elif role == "assistant" and content:
                                input_messages.append(AIMessage(content=content))
                except Exception as hist_err:
                    print(f"[CHAT HISTORY REHYDRATE WARNING] {hist_err}")

            input_messages.append(HumanMessage(content=user_message))

            try:
                # Wrap astream_events with timeout-protected async iterator
                stream_iter = active_graph.astream_events(
                    {
                        "messages": input_messages,
                        "authenticated_patient_uid": auth_uid
                    },
                    config=config,
                    version="v2"
                ).__aiter__()

                while True:
                    try:
                        event = await asyncio.wait_for(stream_iter.__anext__(), timeout=REQUEST_TIMEOUT_SECONDS)
                    except StopAsyncIteration:
                        break

                    evt_name = event["event"]

                    if evt_name == "on_chat_model_start":
                        run_text_buffer = []
                        is_tool_call_turn = False
                        turn_streamed = False
                        yield ": keepalive\n\n"

                    elif evt_name == "on_chat_model_stream":
                        chunk = event["data"]["chunk"]
                        if hasattr(chunk, "tool_call_chunks") and chunk.tool_call_chunks:
                            is_tool_call_turn = True
                            continue

                        text_chunk = _extract_text_content(chunk.content)

                        if text_chunk and not is_tool_call_turn:
                            run_text_buffer.append(text_chunk)
                            # Direct streaming: yield chunk immediately if no tools needed or tools already finished
                            if zero_tool_intent or tools_have_run:
                                if t_first_token is None:
                                    t_first_token = time.perf_counter()
                                    ttft_ms = (t_first_token - t_request_start) * 1000
                                    print(f"[PERF REALTIME STREAM] TTFT: {ttft_ms:.0f}ms")
                                turn_streamed = True
                                accumulated_full_text.append(text_chunk)
                                yield f"data: {json.dumps({'type': 'content', 'text': text_chunk})}\n\n"

                    elif evt_name == "on_chat_model_end":
                        output = event["data"].get("output")
                        has_tool_calls = (
                            output is not None
                            and hasattr(output, "tool_calls")
                            and output.tool_calls
                        )
                        if has_tool_calls:
                            run_text_buffer = []
                        else:
                            final_text = "".join(run_text_buffer)
                            if not final_text and output and hasattr(output, "content") and output.content:
                                final_text = _extract_text_content(output.content)

                            # If tokens were not streamed chunk-by-chunk for this turn, emit final_text now
                            if not turn_streamed and final_text:
                                if t_first_token is None:
                                    t_first_token = time.perf_counter()
                                    ttft_ms = (t_first_token - t_request_start) * 1000
                                    print(f"[PERF BATCH FALLBACK] TTFT: {ttft_ms:.0f}ms")
                                accumulated_full_text.append(final_text)
                                yield f"data: {json.dumps({'type': 'content', 'text': final_text})}\n\n"

                            complete_resp_str = "".join(accumulated_full_text)
                            if complete_resp_str:
                                try:
                                    set_response_cache(user_message, complete_resp_str, patient_uid=auth_uid or "guest")
                                except Exception as ce:
                                    print(f"[CACHE WARNING] Failed to cache response: {ce}")
                                if is_serverless_env:
                                    try:
                                        save_chat_turn_to_redis(scoped_thread_id, user_message, complete_resp_str)
                                    except Exception as he:
                                        print(f"[CHAT HISTORY SAVE WARNING] {he}")
                            run_text_buffer = []

                    elif evt_name == "on_tool_start":
                        yield ": keepalive\n\n"

                    elif evt_name == "on_tool_end":
                        tools_have_run = True
                        tool_runs_completed += 1
                        yield ": keepalive\n\n"
                        if tool_runs_completed >= MAX_TOOL_ROUNDS:
                            print(f"[GUARD] Tool loop detected: {tool_runs_completed} rounds. Force-stopping.")
                            guard_text = "I apologize, I encountered an issue processing your request. Could you please provide more specific details (e.g., exact date in YYYY-MM-DD format and preferred time)?"
                            yield f"data: {json.dumps({'type': 'content', 'text': guard_text})}\n\n"
                            t_first_token = t_first_token or time.perf_counter()
                            break

            except asyncio.TimeoutError:
                print(f"[TIMEOUT] Request exceeded {REQUEST_TIMEOUT_SECONDS}s limit.")
                yield f"data: {json.dumps({'type': 'content', 'text': 'I apologize, the request took too long. Please try again — the server may have been warming up. If this persists, try breaking your request into steps.'})}\n\n"
                t_first_token = t_first_token or time.perf_counter()

            # If no content was ever streamed, send a fallback
            if t_first_token is None:
                yield f"data: {json.dumps({'type': 'content', 'text': 'I apologize, I was unable to generate a response. Please try rephrasing your question.'})}\n\n"

            total_ms = (time.perf_counter() - t_request_start) * 1000
            print(f"[PERF] Total stream duration: {total_ms:.0f}ms")
            yield f"data: {json.dumps({'type': 'done'})}\n\n"

        except Exception as e:
            print(f"[STREAM ERROR] {e}")
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
        finally:
            reset_current_auth_uid(auth_ctx_token)

    stream_resp = StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "X-Accel-Buffering": "no",
        },
    )
    # Preserve any refreshed Set-Cookie headers from silent token renewal
    for header_name, header_val in response.raw_headers:
        if header_name.lower() == b"set-cookie":
            stream_resp.raw_headers.append((header_name, header_val))
    return stream_resp


def normalize_dob(dob_str: str) -> str:
    """Normalize various date formats (YYYY-MM-DD, DD-MM-YYYY, DD/MM/YYYY) to standard YYYY-MM-DD."""
    if not dob_str:
        return ""
    clean = dob_str.strip().replace("/", "-")
    parts = clean.split("-")
    if len(parts) == 3:
        if len(parts[0]) <= 2 and len(parts[2]) == 4:
            return f"{parts[2]}-{parts[1].zfill(2)}-{parts[0].zfill(2)}"
        if len(parts[0]) == 4:
            return f"{parts[0]}-{parts[1].zfill(2)}-{parts[2].zfill(2)}"
    return clean


def normalize_phone_number(phone_str: str) -> str:
    """Extract clean 10-digit mobile number digits."""
    digits = "".join(c for c in phone_str if c.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


@app.post("/api/patients/register")
async def register_patient(req: RegisterRequest, req_raw: Request, response: Response):
    """Direct registration is disabled. All registrations must be verified via Telegram OTP."""
    raise HTTPException(
        status_code=403,
        detail="Direct registration is disabled. Please use the Telegram verification portal (@Medcare_Secure_Auth_bot) to register."
    )


def find_patient_in_db(db, patient_uid_or_phone: str, phone_str: str = ""):
    """Flexible patient lookup by Patient ID (case-insensitive) or Registered Mobile Number."""
    all_patients = db.query(Patient).all()
    cleaned_uid = (patient_uid_or_phone or "").strip().lower()
    target_phone = normalize_phone_number(phone_str or patient_uid_or_phone or "")

    # 1. Match by Patient ID (case-insensitive, handles 'pat-xxx' and 'xxx')
    if cleaned_uid and not cleaned_uid.isdigit():
        for p in all_patients:
            p_id = p.id.strip().lower()
            if p_id == cleaned_uid or p_id.replace("pat-", "") == cleaned_uid.replace("pat-", ""):
                return p

    # 2. Match by Phone Number (checks decrypted phone AND raw stored phone)
    if target_phone:
        for p in all_patients:
            raw_phone = normalize_phone_number(p.phone or "")
            dec_phone = normalize_phone_number(decrypt_value(p.phone) if p.phone else "")
            if (dec_phone and dec_phone == target_phone) or (raw_phone and raw_phone == target_phone):
                return p

    # 3. Fallback: If cleaned_uid was numeric phone digits
    if cleaned_uid and cleaned_uid.isdigit() and len(cleaned_uid) >= 10:
        digits = cleaned_uid[-10:]
        for p in all_patients:
            raw_phone = normalize_phone_number(p.phone or "")
            dec_phone = normalize_phone_number(decrypt_value(p.phone) if p.phone else "")
            if (dec_phone and dec_phone == digits) or (raw_phone and raw_phone == digits):
                return p

    return None


@app.post("/api/patients/login")
async def login_patient(req: LoginRequest, req_raw: Request, response: Response):
    """Direct login is disabled. All sign-ins must be verified via Telegram OTP."""
    raise HTTPException(
        status_code=403,
        detail="Direct sign-in is disabled. Please use the Telegram verification portal (@Medcare_Secure_Auth_bot) to receive your 6-digit login token."
    )


@app.post("/api/patients/select-profile")
async def select_patient_profile(req: SelectProfileRequest, response: Response, req_raw: Request):
    """Issue secure session cookies and Bearer JWT for a chosen family profile ONLY after verified phone ownership."""
    from services.serverless_store import rehydrate_patient_by_uid, save_patient_profile_to_redis
    response.headers["Cache-Control"] = "no-store"
    client_ip = req_raw.client.host if req_raw.client else "unknown"
    db = get_db()
    try:
        verified_phone = get_verified_selection_phone(req_raw, db)
        if not verified_phone:
            raise HTTPException(
                status_code=401,
                detail="Phone verification required before selecting a family profile. Please verify your OTP first."
            )

        patient = rehydrate_patient_by_uid(db, req.patient_uid.strip())
        if not patient:
            raise HTTPException(status_code=404, detail="Selected profile not found.")

        raw_pat_phone = normalize_phone_number(patient.phone or "")
        dec_pat_phone = normalize_phone_number(decrypt_value(patient.phone) if patient.phone else "")
        if verified_phone not in (raw_pat_phone, dec_pat_phone):
            log_audit_event(
                request_id=str(uuid.uuid4()),
                action="SELECT_PROFILE",
                status="FAILED",
                patient_uid=patient.id,
                ip_address=client_ip,
                user_agent=req_raw.headers.get("User-Agent"),
                details=f"Unauthorized attempt to select profile {patient.id} from phone {verified_phone}."
            )
            raise HTTPException(status_code=403, detail="Unauthorized to access this patient profile.")

        save_patient_profile_to_redis(patient, plain_phone=verified_phone)
        access_token, refresh_token = create_tokens(patient.id)
        set_jwt_cookies(response, access_token, refresh_token, req_raw)
        response.delete_cookie(key="ProfileSelectionToken", path="/")

        log_audit_event(
            request_id=str(uuid.uuid4()),
            action="SELECT_PROFILE",
            status="SUCCESS",
            patient_uid=patient.id,
            ip_address=client_ip,
            user_agent=req_raw.headers.get("User-Agent"),
            details=f"Patient {patient.name} ({patient.id}) active in session."
        )

        return {
            "success": True,
            "patient_uid": patient.id,
            "name": patient.name,
            "access_token": access_token,
            "refresh_token": refresh_token,
        }
    finally:
        db.close()


@app.post("/api/auth/telegram/initiate")
async def initiate_telegram_auth(req: TelegramAuthInitiateRequest, req_raw: Request):
    """Initiate a Telegram OTP authentication session for @Medcare_Secure_Auth_bot."""
    from services.telegram_auth_service import create_auth_session

    ip_addr = req_raw.client.host if req_raw.client else "unknown"
    ip_remaining = check_ip_lockout(ip_addr)
    if ip_remaining:
        raise HTTPException(
            status_code=423,
            detail=f"Too many failed verification attempts from this IP. Try again in {int(ip_remaining // 60) + 1} minutes."
        )

    db = get_db()
    try:
        target_phone = normalize_phone_number(req.phone or req.patient_uid or "")
        if not target_phone or len(target_phone) < 10:
            raise HTTPException(status_code=400, detail="Please enter a valid 10-digit registered mobile number.")

        if req.flow == "login":
            # Rehydrate any Redis-persisted profiles for this phone on cold serverless containers
            try:
                from services.serverless_store import rehydrate_patients_by_phone
                rehydrate_patients_by_phone(db, target_phone)
            except Exception as rh_err:
                print(f"[AUTH LOGIN REHYDRATE WARNING] {rh_err}")

            # Check if any patient exists with this phone or UID
            patient = None
            try:
                patient = find_patient_in_db(db, req.patient_uid, target_phone)
                if not patient:
                    all_patients = db.query(Patient).all()
                    for p in all_patients:
                        raw_phone = normalize_phone_number(p.phone or "")
                        p_phone = normalize_phone_number(decrypt_value(p.phone) if p.phone else "")
                        if (p_phone and p_phone == target_phone) or (raw_phone and raw_phone == target_phone):
                            patient = p
                            break
            except Exception as dbe:
                print(f"[AUTH LOGIN DB WARNING] {dbe}")

            # Auto-create admin profile if admin phone (6398023059) initiates login on a fresh DB
            admin_phone = normalize_phone_number(getattr(settings, "ADMIN_PHONE", "6398023059"))
            if not patient and target_phone == admin_phone:
                try:
                    from database.setup import _ensure_admin_patient
                    _ensure_admin_patient(db)
                    patient = find_patient_in_db(db, "pat-admin-uuid", target_phone)
                except Exception:
                    pass

            if not patient:
                raise HTTPException(
                    status_code=404,
                    detail="No patient profile found with this mobile number. Click 'Register profile here' to create your account in 10 seconds!"
                )

            acc_remaining = check_account_lockout(patient)
            if acc_remaining:
                raise HTTPException(
                    status_code=423,
                    detail=f"This account is temporarily locked due to failed attempts. Try again in {int(acc_remaining.total_seconds() // 60) + 1} minutes."
                )

            session_info = create_auth_session(
                flow="login",
                data={
                    "patient_uid": req.patient_uid.strip() if req.patient_uid else "",
                    "phone": target_phone,
                    "dob": req.dob or ""
                },
                base_url=str(req_raw.base_url).rstrip("/")
            )
            return {"success": True, **session_info}

        elif req.flow == "register":
            clean_name = req.name.strip()
            if not clean_name:
                raise HTTPException(status_code=400, detail="Please enter your full name.")

            # Check if exact same Name + Phone already exists
            exact_match = None
            try:
                all_patients = db.query(Patient).all()
                for ep in all_patients:
                    ep_phone = normalize_phone_number(decrypt_value(ep.phone) if ep.phone else "")
                    if ep_phone == target_phone and ep.name.strip().lower() == clean_name.lower():
                        exact_match = ep
                        break
            except Exception as dbe:
                print(f"[AUTH REG DB WARNING] {dbe}")

            session_info = create_auth_session(
                flow="register",
                data={
                    "name": clean_name,
                    "dob": req.dob.strip() if req.dob else "",
                    "phone": target_phone,
                    "is_existing": exact_match is not None,
                    "existing_uid": exact_match.id if exact_match else ""
                },
                base_url=str(req_raw.base_url).rstrip("/")
            )
            return {"success": True, **session_info}
        else:
            raise HTTPException(status_code=400, detail="Invalid auth flow requested.")
    finally:
        db.close()


@app.post("/api/auth/telegram/verify")
async def verify_telegram_auth(req: TelegramAuthVerifyRequest, req_raw: Request, response: Response):
    """Verify 6-digit Telegram OTP with IP lockout, 3-attempt limit, and secure Multi-Profile Family Selection."""
    from services.telegram_auth_service import verify_session_otp

    req_id = str(uuid.uuid4())
    ip_addr = req_raw.client.host if req_raw.client else "unknown"

    # 1. Enforce IP Brute-Force Lockout
    ip_remaining = check_ip_lockout(ip_addr)
    if ip_remaining:
        raise HTTPException(
            status_code=423,
            detail=f"Too many failed verification attempts from this location. Temporarily locked. Try again in {int(ip_remaining // 60) + 1} minutes."
        )

    # 2. Verify Session OTP (bound to req.auth_session_id, with safe fallback to latest session for same phone)
    session_id = req.auth_session_id
    target_phone = normalize_phone_number(req.phone or req.patient_uid or "")
    from services.telegram_auth_service import _load_session_by_id, _get_redis_cache
    phone_sid = None
    if target_phone:
        rcache = _get_redis_cache()
        if rcache:
            try:
                _ps = rcache.get(f"tg_phone:{target_phone}")
                if isinstance(_ps, str) and _ps.startswith("auth_"):
                    phone_sid = _ps
            except Exception:
                pass

    if (not session_id or not _load_session_by_id(session_id)) and phone_sid:
        session_id = phone_sid

    result = verify_session_otp(session_id, req.otp)
    if (not result or not result.get("success")) and phone_sid and phone_sid != session_id:
        alt_result = verify_session_otp(phone_sid, req.otp)
        if alt_result and alt_result.get("success"):
            result = alt_result
    if not result or not result.get("success"):
        increment_ip_failed_attempt(ip_addr)
        err_msg = (result or {}).get("error") or "Invalid or expired verification code. Please tap START on @Medcare_Secure_Auth_bot to get your code."
        log_audit_event(
            request_id=req_id,
            action="VERIFY_TELEGRAM_OTP",
            status="FAILED",
            patient_uid=req.patient_uid or None,
            ip_address=ip_addr,
            user_agent=req_raw.headers.get("User-Agent"),
            details=f"Telegram OTP verification failed for session {req.auth_session_id}: {err_msg}"
        )
        raise HTTPException(status_code=400, detail=err_msg)

    # 3. Valid OTP — clear IP lockout counters
    clear_ip_attempts(ip_addr)

    flow = result["flow"]
    p_data = result.get("data", {})
    # Trust phone from the server-side verified session payload first
    verified_phone = normalize_phone_number(p_data.get("phone", "") or req.phone or "")

    from services.serverless_store import (
        rehydrate_patients_by_phone,
        save_patient_profile_to_redis,
    )

    db = get_db()
    try:
        # Ensure any Redis-persisted profiles for this verified phone exist in this container's DB
        try:
            rehydrate_patients_by_phone(db, verified_phone)
        except Exception as rh_err:
            print(f"[VERIFY REHYDRATE WARNING] {rh_err}")

        # ── REGISTRATION FLOW ─────────────────────────────────────────
        if flow == "register":
            reg_name = p_data.get("name") or (req.name or "").strip() or "Valued Patient"
            reg_dob = p_data.get("dob") or (req.dob or "").strip()

            existing_patient = None
            if p_data.get("existing_uid"):
                existing_patient = db.query(Patient).filter(Patient.id == p_data["existing_uid"]).first()
            
            if not existing_patient:
                for ep in db.query(Patient).all():
                    ep_phone = normalize_phone_number(decrypt_value(ep.phone) if ep.phone else "")
                    if ep_phone and ep_phone == verified_phone and ep.name.strip().lower() == reg_name.lower():
                        existing_patient = ep
                        break

            if existing_patient:
                patient = existing_patient
            else:
                new_uid = f"pat-{uuid.uuid4().hex[:12]}"
                age = 0
                if reg_dob:
                    try:
                        dob_date = datetime.strptime(reg_dob, "%Y-%m-%d")
                        age = (datetime.utcnow() - dob_date).days // 365
                    except Exception:
                        pass

                patient = Patient(
                    id=new_uid,
                    name=reg_name,
                    dob=encrypt_value(reg_dob),
                    age=age,
                    gender="Unknown",
                    phone=encrypt_value(verified_phone),
                    email=encrypt_value(""),
                    address=encrypt_value(""),
                    blood_group=encrypt_value(""),
                    emergency_contact=encrypt_value("")
                )
                db.add(patient)
                db.commit()

            save_patient_profile_to_redis(patient, plain_phone=verified_phone)
            clear_account_attempts(db, patient)
            access_token, refresh_token = create_tokens(patient.id)
            set_jwt_cookies(response, access_token, refresh_token, req_raw)

            log_audit_event(
                request_id=req_id,
                action="REGISTER_TELEGRAM_OTP",
                status="SUCCESS",
                patient_uid=patient.id,
                ip_address=ip_addr,
                user_agent=req_raw.headers.get("User-Agent"),
                details=f"Patient {patient.name} registered and authenticated via Telegram."
            )

            return {
                "success": True,
                "patient_uid": patient.id,
                "name": patient.name,
                "dob": reg_dob,
                "access_token": access_token,
                "refresh_token": refresh_token,
            }

        # ── SIGN IN FLOW (With Multi-Profile Family Support) ────────────
        elif flow == "login":
            target_phone = verified_phone
            target_uid = (p_data.get("patient_uid") or "").strip().lower()

            # Auto-ensure admin profile exists on cold container
            admin_phone = normalize_phone_number(getattr(settings, "ADMIN_PHONE", "6398023059"))
            if target_phone == admin_phone:
                try:
                    from database.setup import _ensure_admin_patient
                    _ensure_admin_patient(db)
                except Exception:
                    pass

            all_patients = db.query(Patient).all()
            matching_patients = []
            
            # Find all profiles belonging to this verified phone number (or specific UID matching that phone)
            for p in all_patients:
                raw_phone = normalize_phone_number(p.phone or "")
                ep_phone = normalize_phone_number(decrypt_value(p.phone) if p.phone else "")
                if target_phone and ((ep_phone and ep_phone == target_phone) or (raw_phone and raw_phone == target_phone)):
                    if p not in matching_patients:
                        matching_patients.append(p)
                elif target_uid and (p.id.lower() == target_uid or p.id.lower().replace("pat-", "") == target_uid.replace("pat-", "")):
                    if not target_phone or ep_phone == target_phone or raw_phone == target_phone:
                        if p not in matching_patients:
                            matching_patients.append(p)

            if not matching_patients:
                raise HTTPException(status_code=404, detail="No patient profile found for this mobile number.")

            for mp in matching_patients:
                save_patient_profile_to_redis(mp, plain_phone=target_phone)

            # If only 1 profile: Log in directly
            if len(matching_patients) == 1:
                patient = matching_patients[0]
                clear_account_attempts(db, patient)
                access_token, refresh_token = create_tokens(patient.id)
                set_jwt_cookies(response, access_token, refresh_token, req_raw)

                log_audit_event(
                    request_id=req_id,
                    action="LOGIN_TELEGRAM_OTP",
                    status="SUCCESS",
                    patient_uid=patient.id,
                    ip_address=ip_addr,
                    user_agent=req_raw.headers.get("User-Agent"),
                    details=f"Patient {patient.name} logged in via Telegram OTP."
                )

                return {
                    "success": True,
                    "multiple_profiles": False,
                    "patient_uid": patient.id,
                    "name": patient.name,
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                }

            # Multiple family profiles exist on this phone: Issue signed ProfileSelectionToken cookie & header token
            sel_token = create_profile_selection_token(target_phone)
            set_profile_selection_cookie(response, sel_token, req_raw)

            profiles = []
            for p in matching_patients:
                dec_dob = decrypt_value(p.dob) if p.dob else ""
                profiles.append({
                    "patient_uid": p.id,
                    "name": p.name,
                    "dob": dec_dob,
                    "age": p.age or ""
                })

            return {
                "success": True,
                "multiple_profiles": True,
                "phone": target_phone,
                "profiles": profiles,
                "profile_selection_token": sel_token,
            }
    finally:
        db.close()


@app.post("/api/telegram/auth-webhook")
async def telegram_auth_webhook(req: Request):
    """Receive incoming Telegram Bot API updates via Webhook (Optimized for Serverless / Vercel)."""
    import hmac as _hmac
    expected_secret = getattr(settings, "TELEGRAM_WEBHOOK_SECRET", "")
    if expected_secret:
        provided_secret = req.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not _hmac.compare_digest(expected_secret, provided_secret):
            raise HTTPException(status_code=403, detail="Invalid Telegram webhook secret token.")

    from services.telegram_auth_service import process_telegram_update, _get_redis_cache
    try:
        data = await req.json()
        rcache = _get_redis_cache()
        if rcache:
            try:
                rcache.set("tg_debug_last_webhook", {"time": time.time(), "payload": data})
            except Exception:
                pass
        process_telegram_update(data)
        return {"ok": True}
    except Exception as e:
        print(f"[WEBHOOK ERROR] {e}")
        return {"ok": False, "error": str(e)}


@app.get("/api/telegram/test-send")
async def telegram_test_send(chat_id: Optional[str] = None):
    """Diagnostic endpoint to test Telegram message delivery live from Vercel."""
    from services.telegram_auth_service import _send_telegram_direct_message, _get_bot_token, _get_active_admin_chat_id, _get_redis_cache

    target_chat = int(chat_id or _get_active_admin_chat_id() or 9224791176)
    token = _get_bot_token()
    token_masked = token[:6] + "..." + token[-4:] if len(token) > 10 else "invalid"

    test_msg = (
        f"🔔 <b>MedCare Vercel Live Diagnostic</b>\n\n"
        f"✅ Bot delivery test from Vercel serverless function.\n"
        f"Timestamp: {datetime.utcnow().isoformat()}Z"
    )

    success = _send_telegram_direct_message(target_chat, test_msg)
    rcache = _get_redis_cache()
    last_send_debug = None
    if rcache:
        try:
            last_send_debug = rcache.get("tg_debug_last_send")
        except Exception:
            pass

    return {
        "success": success,
        "target_chat": target_chat,
        "token_prefix": token[:10],
        "token_masked": token_masked,
        "redis_last_send": last_send_debug
    }


@app.get("/api/telegram/setup-webhook")
async def setup_telegram_webhook_route(request: Request, key: Optional[str] = None):
    """One-click setup endpoint to register the Telegram Webhook with Telegram servers."""
    admin_secret = os.getenv("JWT_SECRET", "")
    if not admin_secret or key != admin_secret:
        raise HTTPException(status_code=403, detail="Unauthorized. Provide valid admin key: ?key=<JWT_SECRET>")
    
    from services.telegram_auth_service import set_telegram_webhook
    base_url = str(request.base_url).rstrip("/")
    if base_url.startswith("http://") and not "localhost" in base_url and not "127.0.0.1" in base_url:
        base_url = base_url.replace("http://", "https://")
        
    result = set_telegram_webhook(base_url)
    return {
        "success": True,
        "base_url": base_url,
        "result": result
    }


@app.post("/api/patients/verify-otp")
async def verify_otp(req: OTPVerifyRequest, req_raw: Request, response: Response):
    """Authenticate patient using Patient ID and OTP, returning JWT session cookies."""
    response.headers["Cache-Control"] = "no-store"
    req_id = str(uuid.uuid4())
    ip_addr = req_raw.client.host

    # 1. Check IP Lockout
    ip_remaining = check_ip_lockout(ip_addr)
    if ip_remaining:
        raise HTTPException(
            status_code=423,
            detail=f"Too many failed login attempts from this location. Temporarily locked. Try again in {int(ip_remaining // 60) + 1} minutes."
        )

    db = get_db()
    try:
        patient = db.query(Patient).filter(Patient.id == req.patient_uid.strip()).first()
        if not patient:
            raise HTTPException(status_code=400, detail="Invalid Patient ID.")

        # 2. Check Patient Account Lockout
        acc_remaining = check_account_lockout(patient)
        if acc_remaining:
            raise HTTPException(
                status_code=423,
                detail=f"This account is temporarily locked. Try again in {int(acc_remaining.total_seconds() // 60) + 1} minutes."
            )

        # 3. Verify OTP code
        otp_res = verify_patient_otp(db, patient.id, req.otp, ip_addr)
        if not otp_res["success"]:
            # Mismatch, increment failed attempts
            increment_ip_failed_attempt(ip_addr)
            increment_account_failed_attempt(db, patient, ip_addr)
            
            log_audit_event(
                request_id=req_id,
                action="VERIFY_OTP",
                status="FAILED",
                patient_uid=req.patient_uid,
                ip_address=ip_addr,
                user_agent=req_raw.headers.get("User-Agent"),
                details=f"OTP code verification failed: {otp_res['message']}"
            )
            raise HTTPException(status_code=400, detail=otp_res["message"])

        # 4. Success! Clear lockout counters
        clear_ip_attempts(ip_addr)
        clear_account_attempts(db, patient)

        log_audit_event(
            request_id=req_id,
            action="VERIFY_OTP",
            status="SUCCESS",
            patient_uid=patient.id,
            ip_address=ip_addr,
            user_agent=req_raw.headers.get("User-Agent"),
            details=f"Patient {patient.name} authenticated successfully via OTP."
        )

        access_token, refresh_token = create_tokens(patient.id)
        set_jwt_cookies(response, access_token, refresh_token)

        return {"success": True, "message": "Sign in successful."}
    finally:
        db.close()


@app.post("/api/patients/logout")
async def logout_patient(response: Response, req_raw: Request):
    """Log out patient, clearing cookies."""
    response.headers["Cache-Control"] = "no-store"
    auth_uid = get_authenticated_patient_uid(req_raw)
    client_ip = req_raw.client.host if req_raw.client else "unknown"
    
    # Audit log
    log_audit_event(
        request_id=str(uuid.uuid4()),
        action="LOGOUT",
        status="SUCCESS",
        patient_uid=auth_uid,
        ip_address=client_ip,
        user_agent=req_raw.headers.get("User-Agent")
    )

    response.delete_cookie(key="AccessToken", path="/")
    response.delete_cookie(key="RefreshToken", path="/")
    response.delete_cookie(key="ProfileSelectionToken", path="/")
    return {"success": True, "message": "Logged out successfully"}


@app.get("/api/auth/status")
async def auth_session_status(request: Request, response: Response):
    """Lightweight diagnostic check of current authentication state (cookie or Bearer)."""
    response.headers["Cache-Control"] = "no-store"
    uid, source = get_authenticated_patient_uid_with_source(request, response)
    return {
        "authenticated": bool(uid),
        "auth_source": source,
        "patient_uid": uid or "",
        "has_access_cookie": bool(request.cookies.get("AccessToken")),
        "has_refresh_cookie": bool(request.cookies.get("RefreshToken")),
        "has_bearer_header": bool(_extract_bearer_token(request)),
    }


@app.get("/api/patients/me")
async def get_current_patient_profile(request: Request, response: Response):
    """Retrieve details of the currently authenticated patient."""
    from services.serverless_store import rehydrate_patient_by_uid, save_patient_profile_to_redis
    response.headers["Cache-Control"] = "no-store"
    patient_uid = get_authenticated_patient_uid(request, response)
    client_ip = request.client.host if request.client else "unknown"
    
    if not patient_uid:
        raise HTTPException(status_code=401, detail="Not authenticated.")

    db = get_db()
    try:
        patient = rehydrate_patient_by_uid(db, patient_uid)
        if not patient:
            raise HTTPException(status_code=404, detail="Patient profile not found.")

        save_patient_profile_to_redis(patient)
        access_token, refresh_token = create_tokens(patient.id)
        set_jwt_cookies(response, access_token, refresh_token, request)

        # Log audit log
        log_audit_event(
            request_id=str(uuid.uuid4()),
            action="VIEW_PROFILE",
            status="SUCCESS",
            patient_uid=patient_uid,
            ip_address=client_ip,
            user_agent=request.headers.get("User-Agent"),
            resource=f"patients/{patient_uid}"
        )

        return {
            "success": True,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "patient": {
                "patient_uid": patient.id,
                "name": patient.name,
                "dob": decrypt_value(patient.dob),
                "age": patient.age,
                "gender": patient.gender,
                "phone": decrypt_value(patient.phone),
                "email": decrypt_value(patient.email),
                "address": decrypt_value(patient.address),
                "blood_group": decrypt_value(patient.blood_group),
                "emergency_contact": decrypt_value(patient.emergency_contact)
            }
        }
    finally:
        db.close()


@app.get("/api/health")
async def health_check():
    """System health endpoint reporting status of Database, Redis, and LLM configurations."""
    is_serverless = bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))
    health_status = {
        "status": "healthy",
        "agent_ready": (agent_graph is not None) or is_serverless,
        "database": "unhealthy",
        "redis": "unhealthy",
        "primary_llm": "unknown"
    }

    # 1. Database Check
    db = get_db()
    try:
        from sqlalchemy import text
        db.execute(text("SELECT 1"))
        health_status["database"] = "healthy"
    except Exception as e:
        health_status["status"] = "unhealthy"
        health_status["database"] = f"unhealthy: {e}"
    finally:
        db.close()

    # 2. Redis Check
    from knowledge.cache import embedding_cache
    if embedding_cache.is_connected:
        health_status["redis"] = "healthy"
    else:
        health_status["redis"] = "degraded (falling back to in-memory TTLCache)"

    # 3. LLM Configuration Check
    from config import settings as _s
    if _s.LLM_PROVIDER == "nvidia" and _s.NVIDIA_API_KEY:
        health_status["primary_llm"] = f"configured (NVIDIA: {_s.NVIDIA_LLM_MODEL})"
    elif _s.LLM_PROVIDER == "gemini" and _s.GOOGLE_API_KEY:
        health_status["primary_llm"] = f"configured (Gemini: {_s.LLM_MODEL})"
    elif _s.OPENROUTER_API_KEY:
        health_status["primary_llm"] = f"configured (OpenRouter: {_s.OPENROUTER_MODEL})"
    else:
        health_status["primary_llm"] = "unconfigured"
        health_status["status"] = "degraded"

    return health_status


# ── Typing Pre-Warm Endpoint ─────────────────────────────────────────
class PrewarmRequest(BaseModel):
    text: str

@app.post("/api/chat/prewarm")
async def prewarm_chat(req: PrewarmRequest, background_tasks: BackgroundTasks):
    """Pre-warm vector embeddings in the background as the user types."""
    query = req.text.strip()
    if not query or len(query) < 4:
        return {"status": "ignored"}

    def _do_prewarm():
        try:
            from agent.intent_classifier import classify_intent
            intent = classify_intent(query)
            # Only pre-warm embeddings for queries likely to hit RAG search
            if intent.get("intent") not in ["CHITCHAT", "DIRECT_ACTION", "BOOKING_INTENT"]:
                from knowledge.ingest import _get_embeddings
                from knowledge.cache import embedding_cache
                # Use the same key format as rag_tool.py: "{patient_uid}:{query}"
                norm_key = f"guest:{query.strip()}"
                if not embedding_cache.get(norm_key):
                    emb_model = _get_embeddings()
                    vec = emb_model.embed_query(query)
                    embedding_cache.set(norm_key, vec)
                    print(f"[PREWARM] Pre-computed embedding vector for: '{query}'")
                else:
                    print(f"[PREWARM] Embedding already cached for: '{query}'")
        except Exception as e:
            print(f"[PREWARM WARNING] Pre-warm failed silently: {e}")

    background_tasks.add_task(_do_prewarm)
    return {"status": "prewarming"}


# ── Admin Live Database Dashboard & Real-Time Data API ───────────────
@app.get("/api/admin/download-db")
async def download_database_file(key: Optional[str] = None):
    """Download the live production SQLite hospital.db database file."""
    admin_secret = os.getenv("JWT_SECRET", "")
    if not admin_secret or key != admin_secret:
        raise HTTPException(status_code=403, detail="Unauthorized. Provide valid admin key.")
    
    db_path = BACKEND_DIR / "hospital.db"
    if not db_path.exists():
        db_path = BACKEND_DIR.parent / "hospital.db"
    if not db_path.exists():
        db_path = Path("/tmp/hospital.db")
    
    if not db_path.exists():
        raise HTTPException(status_code=404, detail="Database file not found on disk.")
    
    return FileResponse(
        str(db_path),
        media_type="application/x-sqlite3",
        filename=f"hospital_live_backup_{int(time.time())}.db",
        headers={"Cache-Control": "no-store"}
    )


@app.get("/api/admin/data")
async def get_admin_live_data(key: Optional[str] = None, response: Response = None):
    """Real-time JSON endpoint for live admin dashboard polling."""
    if response:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    
    admin_secret = os.getenv("JWT_SECRET", "")
    if not admin_secret or key != admin_secret:
        raise HTTPException(status_code=403, detail="Unauthorized. Provide valid admin key.")

    db = get_db()
    try:
        from database.models import Patient, Doctor, Appointment, Billing, AuditLog
        from database.encrypt import decrypt_value

        all_patients = db.query(Patient).all()
        all_doctors = db.query(Doctor).all()
        all_appointments = db.query(Appointment).order_by(Appointment.id.desc()).all()
        all_bills = db.query(Billing).order_by(Billing.id.desc()).all()
        all_audits = db.query(AuditLog).order_by(AuditLog.timestamp.desc()).limit(20).all()

        pat_map = {p.id: p for p in all_patients}
        doc_map = {d.id: d for d in all_doctors}

        patients_list = []
        for p in all_patients:
            phone = decrypt_value(p.phone) if p.phone else "N/A"
            dob = decrypt_value(p.dob) if p.dob else "N/A"
            patients_list.append({
                "id": p.id,
                "name": p.name,
                "dob": dob,
                "phone": phone,
                "created_at": p.created_at.strftime("%Y-%m-%d %H:%M:%S") if p.created_at else "N/A"
            })

        appointments_list = []
        for a in all_appointments:
            pat = pat_map.get(a.patient_id)
            doc = doc_map.get(a.doctor_id)
            pat_name = pat.name if pat else (a.patient.name if a.patient else a.patient_id)
            doc_name = doc.name if doc else (a.doctor.name if a.doctor else f"Doctor #{a.doctor_id}")
            status = a.status.value if hasattr(a.status, "value") else str(a.status)
            
            clean_doc_name = doc_name if doc_name.startswith("Dr. ") else f"Dr. {doc_name}"
            appointments_list.append({
                "uid": a.appointment_uid,
                "patient_name": pat_name,
                "patient_id": a.patient_id,
                "doctor_name": clean_doc_name,
                "date": str(a.date),
                "time": str(a.time),
                "status": status,
                "reason": a.reason or "General Consultation",
                "created_at": a.created_at.strftime("%Y-%m-%d %H:%M:%S") if a.created_at else "N/A"
            })

        bills_list = []
        for b in all_bills:
            pat = pat_map.get(b.patient_id)
            pat_name = pat.name if pat else b.patient_id
            status = b.status.value if hasattr(b.status, "value") else str(b.status)
            bills_list.append({
                "bill_number": b.bill_number,
                "patient_name": pat_name,
                "amount": b.amount,
                "paid": b.paid,
                "status": status,
                "created_at": b.created_at.strftime("%Y-%m-%d %H:%M:%S") if b.created_at else "N/A"
            })

        audits_list = []
        for l in all_audits:
            audits_list.append({
                "time": l.timestamp.strftime("%H:%M:%S"),
                "action": l.action,
                "status": l.status,
                "patient_uid": l.patient_uid or "-",
                "ip": l.ip_address or "-"
            })

        return {
            "success": True,
            "server_time": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
            "counts": {
                "patients": len(patients_list),
                "appointments": len(appointments_list),
                "bills": len(bills_list),
                "doctors": len(all_doctors)
            },
            "patients": patients_list,
            "appointments": appointments_list,
            "bills": bills_list,
            "audits": audits_list
        }
    finally:
        db.close()


@app.get("/api/admin/dashboard", response_class=HTMLResponse)
async def admin_database_dashboard(key: Optional[str] = None):
    """View the live cloud database snapshot with automated real-time 3-second live sync."""
    admin_secret = os.getenv("JWT_SECRET", "")
    if not admin_secret or key != admin_secret:
        return HTMLResponse(
            "<h3>🔒 Admin Access Required</h3>"
            "<p>Please provide the valid admin key in the URL: <code>?key=&lt;JWT_SECRET&gt;</code></p>",
            status_code=403
        )

    html_content = """<!DOCTYPE html>
<html lang="en">
<head>
    <title>🏥 MedCare Hospital — Live Production Command Center</title>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🏥</text></svg>">
    <style>
        :root {{
            --bg: #0f172a;
            --card-bg: #1e293b;
            --text-main: #f8fafc;
            --text-muted: #94a3b8;
            --accent: #0ea5e9;
            --accent-green: #10b981;
            --border: #334155;
        }}
        * {{ box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background: var(--bg);
            color: var(--text-main);
            margin: 0;
            padding: 24px;
            min-height: 100vh;
        }}
        .header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            background: var(--card-bg);
            padding: 20px 24px;
            border-radius: 14px;
            border: 1px solid var(--border);
            margin-bottom: 24px;
            flex-wrap: wrap;
            gap: 16px;
        }}
        .title-group {{ display: flex; align-items: center; gap: 12px; }}
        .badge-live {{
            background: rgba(16, 185, 129, 0.2);
            color: #34d399;
            border: 1px solid #10b981;
            padding: 4px 10px;
            border-radius: 20px;
            font-size: 12px;
            font-weight: 700;
            display: inline-flex;
            align-items: center;
            gap: 6px;
        }}
        .pulse-dot {{
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background: #10b981;
            box-shadow: 0 0 0 rgba(16, 185, 129, 0.7);
            animation: pulse 1.8s infinite;
        }}
        @keyframes pulse {{
            0% {{ box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7); }}
            70% {{ box-shadow: 0 0 0 8px rgba(16, 185, 129, 0); }}
            100% {{ box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }}
        }}
        .actions {{ display: flex; gap: 10px; align-items: center; }}
        .btn {{
            padding: 9px 16px;
            border-radius: 8px;
            text-decoration: none;
            font-weight: 600;
            font-size: 13px;
            display: inline-flex;
            align-items: center;
            gap: 6px;
            cursor: pointer;
            border: none;
            transition: all 0.2s;
        }}
        .btn-refresh {{ background: #334155; color: white; }}
        .btn-refresh:hover {{ background: #475569; }}
        .btn-download {{ background: #059669; color: white; }}
        .btn-download:hover {{ background: #047857; }}
        .metrics {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
            gap: 16px;
            margin-bottom: 24px;
        }}
        .metric-card {{
            background: var(--card-bg);
            padding: 18px 20px;
            border-radius: 12px;
            border: 1px solid var(--border);
        }}
        .metric-card h3 {{
            margin: 0 0 8px;
            font-size: 13px;
            color: var(--text-muted);
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }}
        .metric-card .num {{
            font-size: 32px;
            font-weight: 800;
            color: var(--accent);
        }}
        .section {{
            background: var(--card-bg);
            padding: 20px 24px;
            border-radius: 14px;
            border: 1px solid var(--border);
            margin-bottom: 24px;
        }}
        .section-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 14px;
            border-bottom: 1px solid var(--border);
            padding-bottom: 12px;
        }}
        h2 {{ margin: 0; font-size: 18px; font-weight: 700; color: #e2e8f0; }}
        .search-box {{
            background: #0f172a;
            border: 1px solid var(--border);
            padding: 7px 12px;
            border-radius: 6px;
            color: white;
            font-size: 13px;
            width: 220px;
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 13.5px;
        }}
        th, td {{
            padding: 12px 14px;
            text-align: left;
            border-bottom: 1px solid #334155;
        }}
        th {{
            background: #0f172a;
            color: #94a3b8;
            font-weight: 600;
            text-transform: uppercase;
            font-size: 11.5px;
            letter-spacing: 0.5px;
        }}
        tr:hover {{ background: rgba(255, 255, 255, 0.03); }}
        code {{
            background: #0f172a;
            color: #38bdf8;
            padding: 3px 6px;
            border-radius: 4px;
            font-size: 12px;
            border: 1px solid #1e293b;
        }}
        .badge {{
            padding: 3px 10px;
            border-radius: 12px;
            font-size: 11px;
            font-weight: 700;
            text-transform: uppercase;
        }}
        .badge-booked {{ background: rgba(16, 185, 129, 0.2); color: #34d399; border: 1px solid #10b981; }}
        .badge-pending {{ background: rgba(245, 158, 11, 0.2); color: #fbbf24; border: 1px solid #f59e0b; }}
        .badge-completed {{ background: rgba(14, 165, 233, 0.2); color: #38bdf8; border: 1px solid #0ea5e9; }}
        .empty-row {{ text-align: center; color: var(--text-muted); padding: 24px; font-style: italic; }}
    </style>
</head>
<body>
    <div class="header">
        <div class="title-group">
            <h1 style="margin:0;font-size:22px;">🏥 MedCare Hospital — Live Control Center</h1>
            <span class="badge-live"><span class="pulse-dot"></span> LIVE SYNC (3s)</span>
        </div>
        <div class="actions">
            <span id="sync-timer" style="font-size:12px;color:var(--text-muted);margin-right:8px;">Updated: Just now</span>
            <button class="btn btn-refresh" onclick="fetchLiveData(true)">🔄 Sync Now</button>
            <a href="/api/admin/download-db?key={key}" class="btn btn-download">⬇️ Download SQLite (.db)</a>
        </div>
    </div>

    <div class="metrics">
        <div class="metric-card"><h3>Total Patients</h3><div class="num" id="cnt-patients">-</div></div>
        <div class="metric-card"><h3>Booked Appointments</h3><div class="num" id="cnt-appointments">-</div></div>
        <div class="metric-card"><h3>Billing Records</h3><div class="num" id="cnt-bills">-</div></div>
        <div class="metric-card"><h3>Doctors on Duty</h3><div class="num" id="cnt-doctors">-</div></div>
    </div>

    <div class="section">
        <div class="section-header">
            <h2>📅 Live Appointments Stream</h2>
            <input type="text" id="filter-appts" class="search-box" placeholder="🔍 Search appointments..." onkeyup="renderAppts()">
        </div>
        <table>
            <thead><tr><th>UID</th><th>Patient</th><th>Doctor</th><th>Date & Time</th><th>Status</th><th>Reason</th></tr></thead>
            <tbody id="appts-tbody"><tr><td colspan="6" class="empty-row">Connecting to live database stream...</td></tr></tbody>
        </table>
    </div>

    <div class="section">
        <div class="section-header">
            <h2>👤 Registered Patients</h2>
            <input type="text" id="filter-patients" class="search-box" placeholder="🔍 Search patients..." onkeyup="renderPatients()">
        </div>
        <table>
            <thead><tr><th>Patient ID</th><th>Name</th><th>Date of Birth</th><th>Phone Number</th><th>Registered At</th></tr></thead>
            <tbody id="patients-tbody"><tr><td colspan="5" class="empty-row">Loading patient records...</td></tr></tbody>
        </table>
    </div>

    <div class="section">
        <div class="section-header">
            <h2>💳 Billing & Invoices</h2>
        </div>
        <table>
            <thead><tr><th>Invoice No</th><th>Patient</th><th>Amount</th><th>Paid</th><th>Status</th></tr></thead>
            <tbody id="bills-tbody"><tr><td colspan="5" class="empty-row">Loading billing data...</td></tr></tbody>
        </table>
    </div>

    <div class="section">
        <div class="section-header">
            <h2>🛡️ Live Security Audit Trail (Recent Actions)</h2>
        </div>
        <table>
            <thead><tr><th>Time</th><th>Action</th><th>Status</th><th>Patient</th><th>IP Address</th></tr></thead>
            <tbody id="audits-tbody"><tr><td colspan="5" class="empty-row">Loading audit stream...</td></tr></tbody>
        </table>
    </div>

    <script>
        let cachedData = null;
        function esc(str) {
            return String(str == null ? '' : str).replace(/[&<>"']/g, m => ({
                '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
            })[m]);
        }

        async function fetchLiveData(manual = false) {
            try {
                const res = await fetch('/api/admin/data?key={key}&t=' + Date.now());
                if (!res.ok) throw new Error('HTTP ' + res.status);
                const data = await res.json();
                if (!data.success) return;

                cachedData = data;
                document.getElementById('cnt-patients').innerText = data.counts.patients;
                document.getElementById('cnt-appointments').innerText = data.counts.appointments;
                document.getElementById('cnt-bills').innerText = data.counts.bills;
                document.getElementById('cnt-doctors').innerText = data.counts.doctors;
                
                const now = new Date();
                document.getElementById('sync-timer').innerText = 'Synced at: ' + now.toLocaleTimeString();

                renderAppts();
                renderPatients();
                renderBills();
                renderAudits();
            } catch(e) {
                console.error('Auto-sync error:', e);
                document.getElementById('sync-timer').innerText = 'Sync failed. Reconnecting...';
            }
        }

        function renderAppts() {
            if (!cachedData) return;
            const query = (document.getElementById('filter-appts').value || '').toLowerCase();
            const tbody = document.getElementById('appts-tbody');
            const filtered = cachedData.appointments.filter(a => 
                a.patient_name.toLowerCase().includes(query) ||
                a.doctor_name.toLowerCase().includes(query) ||
                a.uid.toLowerCase().includes(query) ||
                a.date.toLowerCase().includes(query)
            );

            if (filtered.length === 0) {
                tbody.innerHTML = '<tr><td colspan="6" class="empty-row">No appointments found matching your search.</td></tr>';
                return;
            }

            tbody.innerHTML = filtered.map(a => {
                const st = esc((a.status || 'booked').toLowerCase());
                const badgeClass = st === 'booked' ? 'badge-booked' : (st === 'completed' ? 'badge-completed' : 'badge-pending');
                return `<tr>
                    <td><code>${esc(a.uid)}</code></td>
                    <td><b>${esc(a.patient_name)}</b> <small style="color:var(--text-muted)">(${esc(a.patient_id)})</small></td>
                    <td>${esc(a.doctor_name)}</td>
                    <td>${esc(a.date)} @ <b>${esc(a.time)}</b></td>
                    <td><span class="badge ${badgeClass}">${st}</span></td>
                    <td>${esc(a.reason)}</td>
                </tr>`;
            }).join('');
        }

        function renderPatients() {
            if (!cachedData) return;
            const query = (document.getElementById('filter-patients').value || '').toLowerCase();
            const tbody = document.getElementById('patients-tbody');
            const filtered = cachedData.patients.filter(p => 
                p.name.toLowerCase().includes(query) ||
                p.id.toLowerCase().includes(query) ||
                p.phone.includes(query)
            );

            if (filtered.length === 0) {
                tbody.innerHTML = '<tr><td colspan="5" class="empty-row">No registered patients found.</td></tr>';
                return;
            }

            tbody.innerHTML = filtered.map(p => `<tr>
                <td><code>${esc(p.id)}</code></td>
                <td><b>${esc(p.name)}</b></td>
                <td>${esc(p.dob)}</td>
                <td><b>${esc(p.phone)}</b></td>
                <td style="color:var(--text-muted)">${esc(p.created_at)}</td>
            </tr>`).join('');
        }

        function renderBills() {
            if (!cachedData) return;
            const tbody = document.getElementById('bills-tbody');
            if (cachedData.bills.length === 0) {
                tbody.innerHTML = '<tr><td colspan="5" class="empty-row">No invoices generated yet.</td></tr>';
                return;
            }
            tbody.innerHTML = cachedData.bills.map(b => {
                const st = esc((b.status || 'pending').toLowerCase());
                const badgeClass = st === 'paid' ? 'badge-booked' : 'badge-pending';
                return `<tr>
                    <td><code>${esc(b.bill_number)}</code></td>
                    <td><b>${esc(b.patient_name)}</b></td>
                    <td><b>₹${esc(b.amount)}</b></td>
                    <td>₹${esc(b.paid)}</td>
                    <td><span class="badge ${badgeClass}">${st}</span></td>
                </tr>`;
            }).join('');
        }

        function renderAudits() {
            if (!cachedData) return;
            const tbody = document.getElementById('audits-tbody');
            if (cachedData.audits.length === 0) {
                tbody.innerHTML = '<tr><td colspan="5" class="empty-row">No recent audit logs.</td></tr>';
                return;
            }
            tbody.innerHTML = cachedData.audits.map(l => `<tr>
                <td>${esc(l.time)}</td>
                <td><b>${esc(l.action)}</b></td>
                <td><span class="badge badge-booked">${esc(l.status)}</span></td>
                <td><code>${esc(l.patient_uid)}</code></td>
                <td style="color:var(--text-muted)">${esc(l.ip)}</td>
            </tr>`).join('');
        }

        // Initial Load + Auto-Sync every 3 seconds
        fetchLiveData();
        setInterval(() => fetchLiveData(false), 3000);
    </script>
</body>
</html>"""
    return HTMLResponse(
        content=html_content.replace("{key}", key or "medcare"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


# ── Static files & frontend serving (No-Cache headers for live updates) ──
frontend_dir = BACKEND_DIR.parent / "frontend"
if frontend_dir.exists():
    class NoCacheStaticFiles(StaticFiles):
        def is_not_modified(self, response_headers, request_headers) -> bool:
            return False

    app.mount("/static", NoCacheStaticFiles(directory=str(frontend_dir)), name="static")


@app.get("/")
async def serve_frontend():
    candidates = [
        frontend_dir / "index.html",
        BACKEND_DIR.parent / "public" / "index.html",
        Path("public/index.html"),
        Path("/var/task/public/index.html"),
        Path("/var/task/frontend/index.html"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return FileResponse(
                str(candidate),
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0"
                }
            )
    return {"message": "Frontend not found. API is running at /api/"}


# ── Entry point ───────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn

    os.chdir(str(BACKEND_DIR))
    should_reload = os.getenv("RELOAD", "false").lower() == "true"
    port_val = int(os.getenv("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port_val, reload=should_reload)
