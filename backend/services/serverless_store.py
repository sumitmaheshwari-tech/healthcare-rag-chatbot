"""Cross-container Upstash Redis persistence helpers for serverless deployments.

Preserves newly registered patient profiles, booked appointments, and multi-turn
chat histories across ephemeral Vercel serverless instances.
"""

import json
import time
from typing import Any, Dict, List, Optional


def _get_redis_cache():
    try:
        from knowledge.cache import response_cache
        return response_cache
    except Exception:
        return None


def _redis_set_json(key: str, value: Any, ttl_seconds: int = 86400 * 30) -> None:
    rcache = _get_redis_cache()
    if not rcache:
        return
    try:
        serialized = json.dumps(value)
        if getattr(rcache, "is_connected", False) and getattr(rcache, "client", None):
            rcache.client.set(key, serialized, ex=ttl_seconds)
        else:
            rcache.fallback.set(key, value)
    except Exception as e:
        print(f"[SERVERLESS STORE WARNING] Failed to save '{key}': {e}")


def _redis_get_json(key: str) -> Any:
    rcache = _get_redis_cache()
    if not rcache:
        return None
    try:
        if getattr(rcache, "is_connected", False) and getattr(rcache, "client", None):
            raw = rcache.client.get(key)
            if raw:
                return json.loads(raw.decode("utf-8"))
            return None
        return rcache.fallback.get(key)
    except Exception as e:
        print(f"[SERVERLESS STORE WARNING] Failed to load '{key}': {e}")
        return None


def save_patient_profile_to_redis(patient_obj, plain_phone: str = "") -> None:
    """Mirror a patient record into Cloud Redis so any serverless container can rehydrate it."""
    if not patient_obj or not getattr(patient_obj, "id", None):
        return
    try:
        from database.encrypt import decrypt_value
        dec_phone = plain_phone or (decrypt_value(patient_obj.phone) if patient_obj.phone else "")
        digits = "".join(c for c in dec_phone if c.isdigit())
        norm_phone = digits[-10:] if len(digits) >= 10 else digits

        record = {
            "id": patient_obj.id,
            "name": patient_obj.name or "Patient",
            "dob_enc": patient_obj.dob or "",
            "age": int(patient_obj.age or 0),
            "gender": patient_obj.gender or "Unknown",
            "phone_enc": patient_obj.phone or "",
            "email_enc": patient_obj.email or "",
            "address_enc": patient_obj.address or "",
            "blood_group_enc": patient_obj.blood_group or "",
            "emergency_contact_enc": patient_obj.emergency_contact or "",
            "updated_at": time.time(),
        }
        _redis_set_json(f"patient_profile:{patient_obj.id}", record, ttl_seconds=86400 * 30)

        if norm_phone and len(norm_phone) == 10:
            existing_uids = _redis_get_json(f"patient_phone_uids:{norm_phone}")
            if not isinstance(existing_uids, list):
                existing_uids = []
            if patient_obj.id not in existing_uids:
                existing_uids.append(patient_obj.id)
                _redis_set_json(
                    f"patient_phone_uids:{norm_phone}",
                    existing_uids,
                    ttl_seconds=86400 * 30,
                )
    except Exception as e:
        print(f"[SERVERLESS STORE WARNING] save_patient_profile_to_redis: {e}")


def rehydrate_patient_by_uid(db, patient_uid: str):
    """Look up patient in DB; if missing on a cold serverless worker, rehydrate from Redis."""
    if not patient_uid:
        return None
    from database.models import Patient

    patient = db.query(Patient).filter(Patient.id == patient_uid).first()
    if patient:
        return patient

    cached = _redis_get_json(f"patient_profile:{patient_uid}")
    if isinstance(cached, dict) and cached.get("id"):
        try:
            patient = Patient(
                id=cached["id"],
                name=cached.get("name") or "Patient",
                dob=cached.get("dob_enc", ""),
                age=int(cached.get("age") or 0),
                gender=cached.get("gender") or "Unknown",
                phone=cached.get("phone_enc", ""),
                email=cached.get("email_enc", ""),
                address=cached.get("address_enc", ""),
                blood_group=cached.get("blood_group_enc", ""),
                emergency_contact=cached.get("emergency_contact_enc", ""),
            )
            db.add(patient)
            db.commit()
            db.refresh(patient)
            print(f"[SERVERLESS STORE] Rehydrated patient {patient_uid} from Redis.")
            return patient
        except Exception as e:
            db.rollback()
            print(f"[SERVERLESS STORE WARNING] Failed to rehydrate {patient_uid}: {e}")
            return db.query(Patient).filter(Patient.id == patient_uid).first()

    # Special fallback: ensure admin profile exists if UID is pat-admin-uuid
    if patient_uid == "pat-admin-uuid":
        try:
            from database.setup import _ensure_admin_patient
            _ensure_admin_patient(db)
            return db.query(Patient).filter(Patient.id == patient_uid).first()
        except Exception:
            pass
    return None


def rehydrate_patients_by_phone(db, normalized_phone: str) -> List[Any]:
    """Rehydrate any patients associated with a 10-digit phone number from Redis into DB."""
    if not normalized_phone or len(normalized_phone) < 10:
        return []
    uids = _redis_get_json(f"patient_phone_uids:{normalized_phone}")
    if not isinstance(uids, list):
        return []
    rehydrated = []
    for uid in uids:
        pat = rehydrate_patient_by_uid(db, str(uid))
        if pat:
            rehydrated.append(pat)
    return rehydrated


def save_chat_turn_to_redis(scoped_thread_id: str, user_text: str, assistant_text: str) -> None:
    """Persist recent chat turns in Redis so multi-turn booking survives serverless cold starts."""
    if not scoped_thread_id or not user_text or not assistant_text:
        return
    key = f"chat_hist:{scoped_thread_id}"
    hist = _redis_get_json(key)
    if not isinstance(hist, list):
        hist = []
    hist.append({"role": "user", "content": user_text[:1500]})
    hist.append({"role": "assistant", "content": assistant_text[:2500]})
    # Keep last 12 messages (6 full turns)
    if len(hist) > 12:
        hist = hist[-12:]
    _redis_set_json(key, hist, ttl_seconds=1800)


def load_chat_history_from_redis(scoped_thread_id: str) -> List[Dict[str, str]]:
    """Load persisted multi-turn chat history from Redis."""
    if not scoped_thread_id:
        return []
    hist = _redis_get_json(f"chat_hist:{scoped_thread_id}")
    return hist if isinstance(hist, list) else []


def save_appointment_to_redis(patient_uid: str, appt_record: Dict[str, Any]) -> None:
    """Mirror booked appointment summary to Redis so appointment lists survive container restarts."""
    if not patient_uid or not appt_record:
        return
    key = f"patient_appts:{patient_uid}"
    appts = _redis_get_json(key)
    if not isinstance(appts, list):
        appts = []
    # Update existing UID or append
    uid = appt_record.get("appointment_uid")
    updated = False
    for idx, item in enumerate(appts):
        if item.get("appointment_uid") == uid:
            appts[idx] = appt_record
            updated = True
            break
    if not updated:
        appts.insert(0, appt_record)
    _redis_set_json(key, appts[:25], ttl_seconds=86400 * 30)


def load_appointments_from_redis(patient_uid: str) -> List[Dict[str, Any]]:
    """Load mirrored appointments for a patient from Redis."""
    if not patient_uid:
        return []
    appts = _redis_get_json(f"patient_appts:{patient_uid}")
    return appts if isinstance(appts, list) else []
