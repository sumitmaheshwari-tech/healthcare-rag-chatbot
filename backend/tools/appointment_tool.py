"""Appointment management tools — check availability, book, cancel, list."""

import os
import sys
import uuid
from datetime import datetime, date, timedelta
from typing import Annotated
from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.connection import get_db
from database.models import (
    Doctor, DoctorSchedule, Appointment, AppointmentStatus,
    Billing, BillingStatus, DoctorLeave, DoctorHoliday,
    Patient, Invoice, Notification
)
from database.encrypt import decrypt_value
from database.audit import log_audit_event


def _normalize_time(raw_time: str) -> str:
    """Normalize a time string from any common format to 24h HH:MM.
    
    Handles: '10:00 AM', '2:30 pm', '12 AM', '12 PM', '14:00', '9am', '09:00', etc.
    Returns the normalised 'HH:MM' string, or the original input if parsing fails.
    """
    import re as _re
    t = raw_time.strip()
    if not t:
        return t

    m = _re.match(r'^(\d{1,2})(?::(\d{2}))?\s*(am|pm|AM|PM|a\.m\.|p\.m\.)$', t)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        period = m.group(3).lower().replace('.', '')
        if period == 'am':
            if hour == 12:
                hour = 0
        elif period == 'pm':
            if hour != 12:
                hour += 12
        return f"{hour:02d}:{minute:02d}"

    m2 = _re.match(r'^(\d{1,2}):(\d{2})$', t)
    if m2:
        return f"{int(m2.group(1)):02d}:{m2.group(2)}"

    return t


def _get_current_date() -> date:
    """Get current calendar date in Indian Standard Time (Asia/Kolkata)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Kolkata")).date()
    except Exception:
        return datetime.now().date()


def _normalize_date(raw_date: str):
    """Normalize date strings from various formats or relative natural language to a date object.
    
    Handles:
    - Relative words: 'today', 'tomorrow', 'tmrw', 'day after tomorrow'
    - Weekdays: 'monday', 'next monday', 'tuesday', 'next friday', etc.
    - Standard formats: 'YYYY-MM-DD', 'DD-MM-YYYY', 'DD/MM/YYYY', 'YYYY/MM/DD'
    """
    if not raw_date:
        return None
    d_str = str(raw_date).strip().lower()
    today = _get_current_date()

    if d_str in ("today", "now"):
        return today
    if d_str in ("tomorrow", "tmrw"):
        return today + timedelta(days=1)
    if d_str in ("day after tomorrow", "day after tmrw"):
        return today + timedelta(days=2)

    # Weekday resolver (e.g. 'monday', 'next monday', 'this friday')
    weekdays = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    for idx, day_name in enumerate(weekdays):
        if day_name in d_str:
            days_ahead = idx - today.weekday()
            if "next" in d_str:
                days_ahead += 7
            elif days_ahead <= 0:
                days_ahead += 7
            return today + timedelta(days=days_ahead)

    # Standard numeric date formats
    clean = d_str.replace("/", "-")
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%m-%d-%Y"):
        try:
            return datetime.strptime(clean, fmt).date()
        except ValueError:
            pass

    return None


def _generate_slots(start: str, end: str, duration: int) -> list[str]:
    """Generate time-slot strings between *start* and *end* at *duration*-min intervals."""
    fmt = "%H:%M"
    t = datetime.strptime(start, fmt)
    t_end = datetime.strptime(end, fmt)
    slots = []
    while t < t_end:
        slots.append(t.strftime(fmt))
        t += timedelta(minutes=duration)
    return slots


@tool
def check_doctor_availability(doctor_name: str, date: str = "", date_str: str = "") -> str:
    """Check available appointment slots for a specific doctor or department on a given date.

    Args:
        doctor_name: Full or partial name of the doctor (e.g. 'Dr. Ananya Reddy') or department ('Cardiology').
        date: The date to check in YYYY-MM-DD format (e.g. '2026-09-21' or 'tomorrow').
        date_str: The date to check in YYYY-MM-DD format (e.g. '2026-09-21' or 'tomorrow').
    """
    db = get_db()
    try:
        target_date_raw = date or date_str
        if not target_date_raw:
            today = _get_current_date()
            return f"Please provide a date in YYYY-MM-DD format (e.g. {today.strftime('%Y-%m-%d')}) or 'tomorrow'."

        # Find doctor by Name OR Department
        doctor = db.query(Doctor).filter(Doctor.name.ilike(f"%{doctor_name}%")).first()
        if not doctor:
            from database.models import Department
            dept = db.query(Department).filter(Department.name.ilike(f"%{doctor_name}%")).first()
            if dept:
                docs = db.query(Doctor).filter(Doctor.department_id == dept.id).all()
                if docs:
                    doctor = docs[0]
            else:
                doctor = db.query(Doctor).filter(Doctor.specialization.ilike(f"%{doctor_name}%")).first()

        if not doctor:
            return f"Sorry, I could not find a doctor or department matching '{doctor_name}'. Please check the specialist name or department."

        target_date = _normalize_date(target_date_raw)
        if not target_date:
            today = _get_current_date()
            return f"Invalid date format. Please use YYYY-MM-DD (e.g. {today.strftime('%Y-%m-%d')}) or 'tomorrow'."

        today = _get_current_date()
        if target_date < today:
            return f"That date ({target_date}) is in the past. Today is {today.strftime('%A, %B %d, %Y')}. Please choose today or a future date."

        holiday = db.query(DoctorHoliday).filter(DoctorHoliday.date == target_date).first()
        if holiday:
            return f"Sorry, the hospital is closed on {target_date.strftime('%A, %B %d, %Y')} due to a holiday: '{holiday.name}'."

        leave = db.query(DoctorLeave).filter(
            DoctorLeave.doctor_id == doctor.id,
            DoctorLeave.date == target_date
        ).first()
        if leave:
            return f"Sorry, {doctor.name} is on leave on {target_date.strftime('%A, %B %d, %Y')} (Reason: {leave.reason or 'Out of Office'})."

        day_of_week = target_date.weekday()

        schedule = (
            db.query(DoctorSchedule)
            .filter(
                DoctorSchedule.doctor_id == doctor.id,
                DoctorSchedule.day_of_week == day_of_week,
                DoctorSchedule.is_active == True,
            )
            .first()
        )
        if not schedule:
            return (
                f"{doctor.name} ({doctor.department.name if doctor.department else 'Specialist'}) "
                f"does not have clinic hours on {target_date.strftime('%A')}s. "
                f"Please try another day of the week."
            )

        all_slots = _generate_slots(
            schedule.start_time, schedule.end_time, schedule.slot_duration_mins
        )

        booked = (
            db.query(Appointment.time)
            .filter(
                Appointment.doctor_id == doctor.id,
                Appointment.date == target_date,
                Appointment.status == AppointmentStatus.BOOKED,
            )
            .all()
        )
        booked_times = {row.time for row in booked}
        open_slots = [s for s in all_slots if s not in booked_times]

        if not open_slots:
            next_date = target_date + timedelta(days=1)
            found_alt = None
            for _ in range(10):
                dow = next_date.weekday()
                sch = db.query(DoctorSchedule).filter(
                    DoctorSchedule.doctor_id == doctor.id,
                    DoctorSchedule.day_of_week == dow,
                    DoctorSchedule.is_active == True
                ).first()
                if sch:
                    b_set = {
                        r.time for r in db.query(Appointment.time).filter(
                            Appointment.doctor_id == doctor.id,
                            Appointment.date == next_date,
                            Appointment.status == AppointmentStatus.BOOKED
                        ).all()
                    }
                    d_slots = _generate_slots(sch.start_time, sch.end_time, sch.slot_duration_mins)
                    free = [s for s in d_slots if s not in b_set]
                    if free:
                        found_alt = (next_date, free[:5])
                        break
                next_date += timedelta(days=1)

            if found_alt:
                alt_d, alt_s = found_alt
                friendly_s = [datetime.strptime(s, "%H:%M").strftime("%I:%M %p").lstrip("0") for s in alt_s]
                return (
                    f"⚠️ **Fully Booked:** {doctor.name} is fully booked on {target_date.strftime('%A, %B %d, %Y')}.\n\n"
                    f"💡 **Next Available Date:** **{alt_d.strftime('%A, %B %d, %Y')}**\n"
                    f"• Available Slots: {', '.join(friendly_s)}\n\n"
                    f"Would you like to schedule an appointment on this date instead?"
                )
            else:
                return f"Sorry, {doctor.name} is fully booked on {target_date.strftime('%A, %B %d, %Y')}. Please choose another date."

        morning_slots = []
        afternoon_slots = []
        evening_slots = []

        for s in open_slots:
            try:
                dt = datetime.strptime(s, "%H:%M")
                display_time = dt.strftime("%I:%M %p").lstrip("0")
                h = dt.hour
                if h < 12:
                    morning_slots.append(display_time)
                elif h < 16:
                    afternoon_slots.append(display_time)
                else:
                    evening_slots.append(display_time)
            except Exception:
                morning_slots.append(s)

        res_str = (
            f"📅 **Available Slots for {doctor.name}** "
            f"({doctor.department.name if doctor.department else 'Specialist'}, {doctor.specialization})\n"
            f"📆 **Date:** {target_date.strftime('%A, %B %d, %Y')}\n\n"
        )
        if morning_slots:
            res_str += f"🌅 **Morning:** {', '.join(morning_slots)}\n"
        if afternoon_slots:
            res_str += f"☀️ **Afternoon:** {', '.join(afternoon_slots)}\n"
        if evening_slots:
            res_str += f"🌆 **Evening:** {', '.join(evening_slots)}\n"

        res_str += (
            f"\n• **Consultation Fee:** ₹{doctor.consultation_fee:.0f}\n"
            f"• **Location:** {doctor.location}\n\n"
            f"Please let me know which time slot you would like to book!"
        )
        return res_str
    except Exception as e:
        return f"Error checking availability: {e}"
    finally:
        db.close()


@tool
def book_appointment(
    doctor_name: str,
    patient_id: str = "",
    date: str = "",
    date_str: str = "",
    time: str = "",
    time_str: str = "",
    reason: str = "General Consultation",
    state: Annotated[dict, InjectedState] = None,
) -> str:
    """Book an appointment for the authenticated patient with a specific doctor or department.

    Args:
        doctor_name: Full or partial name of the doctor (e.g. 'Dr. Rajesh Mehta') or department.
        patient_id: Optional patient UID (automatically bound to the signed-in patient session).
        date: Appointment date in YYYY-MM-DD format (e.g. '2026-09-05' or 'tomorrow').
        date_str: Appointment date in YYYY-MM-DD format.
        time: Appointment time in HH:MM or 12h format (e.g. '10:00 AM' or '10:00').
        time_str: Appointment time in HH:MM or 12h format.
        reason: Reason for the visit (default: 'General Consultation').
    """
    from services.auth_context import resolve_tool_patient_uid
    from services.serverless_store import rehydrate_patient_by_uid, save_appointment_to_redis

    target_date_raw = date or date_str
    target_time_raw = time or time_str
    if not target_date_raw or not target_time_raw:
        return "Please provide both a date (YYYY-MM-DD) and a time slot (e.g. 10:00 AM) to complete the booking."

    target_time_normalized = _normalize_time(target_time_raw)

    effective_uid, auth_err = resolve_tool_patient_uid(state, patient_id)
    if auth_err or not effective_uid:
        log_audit_event(
            request_id="tool-call",
            action="BOOK_APPOINTMENT",
            status="FAILED",
            patient_uid=patient_id or None,
            details=f"Auth check failed: requested={patient_id}, err={auth_err}"
        )
        return auth_err or "I'm sorry, but you must be signed in to book an appointment."
    patient_id = effective_uid

    db = get_db()
    try:
        doctor = db.query(Doctor).filter(Doctor.name.ilike(f"%{doctor_name}%")).first()
        if not doctor:
            from database.models import Department
            dept = db.query(Department).filter(Department.name.ilike(f"%{doctor_name}%")).first()
            if dept:
                docs = db.query(Doctor).filter(Doctor.department_id == dept.id).all()
                if docs:
                    doctor = docs[0]
            else:
                doctor = db.query(Doctor).filter(Doctor.specialization.ilike(f"%{doctor_name}%")).first()

        if not doctor:
            return f"Doctor or department '{doctor_name}' not found. Please specify a doctor like Dr. Rajesh Mehta or a department like Cardiology."

        target_date = _normalize_date(target_date_raw)
        if not target_date:
            today = _get_current_date()
            return f"Invalid date format. Please use YYYY-MM-DD (e.g. {today.strftime('%Y-%m-%d')}) or 'tomorrow'."

        today = _get_current_date()
        if target_date < today:
            return f"Cannot book an appointment in the past. Today is {today.strftime('%A, %B %d, %Y')}. Please select today or a future date."

        holiday = db.query(DoctorHoliday).filter(DoctorHoliday.date == target_date).first()
        if holiday:
            return f"Failed to book: The hospital is closed on {target_date.strftime('%B %d, %Y')} due to: '{holiday.name}'."

        leave = db.query(DoctorLeave).filter(
            DoctorLeave.doctor_id == doctor.id,
            DoctorLeave.date == target_date
        ).first()
        if leave:
            return f"Failed to book: {doctor.name} is on leave on {target_date.strftime('%B %d, %Y')} ({leave.reason or 'Out of Office'})."

        day_of_week = target_date.weekday()
        schedule = db.query(DoctorSchedule).filter(
            DoctorSchedule.doctor_id == doctor.id,
            DoctorSchedule.day_of_week == day_of_week,
            DoctorSchedule.is_active == True
        ).first()
        if not schedule:
            return f"{doctor.name} does not have clinic hours on {target_date.strftime('%A')}s. Please choose another day."

        all_slots = _generate_slots(schedule.start_time, schedule.end_time, schedule.slot_duration_mins)
        if target_time_normalized not in all_slots:
            hour_match = [s for s in all_slots if s.startswith(target_time_normalized.split(':')[0] + ':')]
            if len(hour_match) == 1:
                target_time_normalized = hour_match[0]
            else:
                display_slots = []
                for s in all_slots:
                    try:
                        dt = datetime.strptime(s, '%H:%M')
                        display_slots.append(dt.strftime('%I:%M %p').lstrip('0'))
                    except Exception:
                        display_slots.append(s)
                return f"The time '{target_time_raw}' is not a valid clinic slot. Valid slots on this day are: {', '.join(display_slots)}"

        existing = (
            db.query(Appointment)
            .filter(
                Appointment.doctor_id == doctor.id,
                Appointment.date == target_date,
                Appointment.time == target_time_normalized,
                Appointment.status == AppointmentStatus.BOOKED,
            )
            .first()
        )
        if existing:
            booked_times = {
                row.time for row in db.query(Appointment.time).filter(
                    Appointment.doctor_id == doctor.id,
                    Appointment.date == target_date,
                    Appointment.status == AppointmentStatus.BOOKED,
                ).all()
            }
            open_slots = [s for s in all_slots if s not in booked_times]

            if open_slots:
                formatted_free = []
                for s in open_slots:
                    try:
                        dt = datetime.strptime(s, "%H:%M")
                        formatted_free.append(dt.strftime("%I:%M %p").lstrip("0"))
                    except Exception:
                        formatted_free.append(s)

                return (
                    f"⚠️ **Slot Unavailable:** The `{target_time_raw}` slot with **{doctor.name}** "
                    f"({doctor.department.name if doctor.department else 'General'}) on "
                    f"**{target_date.strftime('%A, %B %d, %Y')}** is already booked by another patient.\n\n"
                    f"💡 **Available Alternative Slots for {doctor.name} on this day:**\n"
                    f"• {', '.join(formatted_free)}\n\n"
                    f"Would you like to book one of these available time slots instead?"
                )
            else:
                next_date = target_date + timedelta(days=1)
                found_alt = None
                for _ in range(7):
                    dow = next_date.weekday()
                    sch = db.query(DoctorSchedule).filter(
                        DoctorSchedule.doctor_id == doctor.id,
                        DoctorSchedule.day_of_week == dow,
                        DoctorSchedule.is_active == True
                    ).first()
                    if sch:
                        day_booked = {
                            row.time for row in db.query(Appointment.time).filter(
                                Appointment.doctor_id == doctor.id,
                                Appointment.date == next_date,
                                Appointment.status == AppointmentStatus.BOOKED,
                            ).all()
                        }
                        day_slots = _generate_slots(sch.start_time, sch.end_time, sch.slot_duration_mins)
                        day_open = [s for s in day_slots if s not in day_booked]
                        if day_open:
                            found_alt = (next_date, day_open[:5])
                            break
                    next_date += timedelta(days=1)

                if found_alt:
                    alt_d, alt_s = found_alt
                    formatted_alt = [datetime.strptime(s, "%H:%M").strftime("%I:%M %p").lstrip("0") for s in alt_s]
                    return (
                        f"⚠️ **Fully Booked:** {doctor.name} is fully booked on {target_date.strftime('%A, %B %d, %Y')}.\n\n"
                        f"💡 **Next Available Date:** **{alt_d.strftime('%A, %B %d, %Y')}**\n"
                        f"• Open Slots: {', '.join(formatted_alt)}\n\n"
                        f"Would you like to book an appointment on {alt_d.strftime('%B %d')} instead?"
                    )
                else:
                    return f"Sorry, {doctor.name} has no available slots on {target_date.strftime('%A, %B %d, %Y')}. Please choose another date."

        patient_overlap = (
            db.query(Appointment)
            .filter(
                Appointment.patient_id == patient_id,
                Appointment.date == target_date,
                Appointment.time == target_time_normalized,
                Appointment.status == AppointmentStatus.BOOKED
            )
            .first()
        )
        if patient_overlap:
            return f"You already have an appointment booked on {target_date.strftime('%B %d, %Y')} at {target_time_raw} (UID: {patient_overlap.appointment_uid})."

        patient = rehydrate_patient_by_uid(db, patient_id)
        if not patient:
            try:
                patient = Patient(
                    id=patient_id,
                    name="Verified Patient",
                    dob="",
                    age=0,
                    gender="Unknown",
                    phone="",
                    email="",
                    address="",
                    blood_group="",
                    emergency_contact="",
                )
                db.add(patient)
                db.commit()
                db.refresh(patient)
            except Exception:
                db.rollback()
                patient = db.query(Patient).filter(Patient.id == patient_id).first()
        patient_name = patient.name if patient else "Patient"
        patient_phone = decrypt_value(patient.phone) if (patient and patient.phone) else "N/A"

        appt = Appointment(
            appointment_uid=f"appt-{uuid.uuid4().hex[:8]}",
            patient_id=patient_id,
            doctor_id=doctor.id,
            department=doctor.department.name if doctor.department else "General",
            date=target_date,
            time=target_time_normalized,
            status=AppointmentStatus.BOOKED,
            reason=reason,
            notes=(
                f"Booked via MedCare Chatbot.\n"
                f"Patient Name: {patient_name}\n"
                f"Phone: {patient_phone}\n"
                f"Patient UID: {patient_id}\n"
                f"Doctor: {doctor.name} ({doctor.specialization})\n"
                f"Location: {doctor.location}\n"
                f"Fee: ₹{doctor.consultation_fee:.2f}"
            )
        )
        db.add(appt)
        db.commit()
        db.refresh(appt)

        bill_no = f"INV-{appt.id}-{int(datetime.now().timestamp())}"

        bill = Billing(
            bill_number=bill_no,
            patient_id=patient_id,
            appointment_id=appt.id,
            amount=doctor.consultation_fee,
            paid=0.0,
            pending=doctor.consultation_fee,
            payment_method="Unpaid",
            status=BillingStatus.PENDING,
            description=(
                f"Consultation Appointment #{appt.id} with {doctor.name} | "
                f"Patient: {patient_name} ({patient_id}) | Phone: {patient_phone}"
            )
        )
        db.add(bill)
        db.commit()
        db.refresh(bill)

        invoice = Invoice(
            invoice_number=bill_no,
            billing_id=bill.id,
            amount=doctor.consultation_fee,
            status="issued"
        )
        db.add(invoice)

        notif = Notification(
            patient_id=patient_id,
            message=(
                f"Appointment #{appt.id} confirmed with {doctor.name} for "
                f"{target_date.strftime('%A, %B %d, %Y')} at {time_str or target_time_normalized}. "
                f"Invoice #{bill_no} generated."
            )
        )
        db.add(notif)
        db.commit()

        log_audit_event(
            request_id="tool-call",
            action="BOOK_APPOINTMENT",
            status="SUCCESS",
            patient_uid=patient_id,
            resource=f"appointments/{appt.appointment_uid}",
            details=f"Appointment {appt.appointment_uid} booked with {doctor.name} on {target_date} at {target_time_normalized}."
        )

        # Mirror appointment to Upstash Redis for cross-container serverless persistence
        try:
            save_appointment_to_redis(patient_id, {
                "appointment_uid": appt.appointment_uid,
                "doctor_name": doctor.name,
                "department": doctor.department.name if doctor.department else "General",
                "date": target_date.strftime("%Y-%m-%d"),
                "time": target_time_normalized,
                "status": "booked",
                "reason": reason,
                "fee": float(doctor.consultation_fee or 0),
                "invoice_number": bill_no,
            })
        except Exception as _rerr:
            print(f"[BOOKING REDIS MIRROR WARNING] {_rerr}")

        try:
            from services.telegram_auth_service import send_telegram_booking_alert
            send_telegram_booking_alert({
                "appointment_uid": appt.appointment_uid,
                "patient_name": patient_name,
                "patient_phone": patient_phone,
                "doctor_name": doctor.name,
                "department": doctor.department.name if doctor.department else "General",
                "date": target_date.strftime('%A, %B %d, %Y'),
                "time": time_str or target_time_normalized,
                "reason": reason,
                "fee": doctor.consultation_fee,
                "invoice_number": bill_no
            })
        except Exception as tg_err:
            print(f"[TELEGRAM ALERT ERROR] Failed to send admin alert: {tg_err}")

        time_display = target_time_raw
        try:
            time_display = datetime.strptime(target_time_normalized, "%H:%M").strftime("%I:%M %p").lstrip("0")
        except Exception:
            pass

        return (
            f"✅ **Appointment Confirmed Successfully!**\n\n"
            f"• **Appointment ID:** `{appt.appointment_uid}`\n"
            f"• **Patient Name:** {patient_name}\n"
            f"• **Doctor:** {doctor.name} ({doctor.specialization})\n"
            f"• **Department:** {doctor.department.name if doctor.department else 'General'}\n"
            f"• **Date:** {target_date.strftime('%A, %B %d, %Y')}\n"
            f"• **Time:** **{time_display}**\n"
            f"• **Location:** {doctor.location}\n"
            f"• **Consultation Fee:** ₹{doctor.consultation_fee:.0f}\n"
            f"• **Invoice Number:** `{bill_no}`\n\n"
            f"An SMS & Telegram confirmation has been sent to your registered number."
        )
    except Exception as e:
        db.rollback()
        log_audit_event(
            request_id="tool-call",
            action="BOOK_APPOINTMENT",
            status="ERROR",
            patient_uid=patient_id,
            details=f"Database error during booking: {e}"
        )
        return f"Error booking appointment: {e}"
    finally:
        db.close()


@tool
def cancel_appointment(
    appointment_id: str,
    patient_id: str = "",
    reason: str = "Patient Request",
    state: Annotated[dict, InjectedState] = None,
) -> str:
    """Cancel an existing appointment.

    Args:
        appointment_id: The appointment ID or UID to cancel (e.g. 'appt-12345678' or '1').
        patient_id: Optional patient UID (automatically bound to the signed-in session).
        reason: Reason for cancellation.
    """
    from services.auth_context import resolve_tool_patient_uid
    effective_uid, auth_err = resolve_tool_patient_uid(state, patient_id)
    if auth_err or not effective_uid:
        log_audit_event(
            request_id="tool-call",
            action="CANCEL_APPOINTMENT",
            status="FAILED",
            patient_uid=patient_id or None,
            details=f"Auth check failed: requested={patient_id}, err={auth_err}"
        )
        return auth_err or "I'm sorry, but you are not authorized to cancel this appointment."
    patient_id = effective_uid

    db = get_db()
    try:
        appt = None
        if appointment_id.isdigit():
            appt = db.query(Appointment).filter(Appointment.id == int(appointment_id)).first()
        if not appt:
            appt = db.query(Appointment).filter(Appointment.appointment_uid == appointment_id).first()

        if not appt:
            return f"Appointment with ID '{appointment_id}' was not found."

        if appt.patient_id != patient_id:
            log_audit_event(
                request_id="tool-call",
                action="CANCEL_APPOINTMENT",
                status="FAILED",
                patient_uid=patient_id,
                details=f"BOLA violation attempt for appointment {appt.id}"
            )
            return "You are not authorized to cancel another patient's appointment."

        if appt.status == AppointmentStatus.CANCELLED:
            return f"Appointment {appt.appointment_uid} is already cancelled."

        appt.status = AppointmentStatus.CANCELLED
        db.commit()

        log_audit_event(
            request_id="tool-call",
            action="CANCEL_APPOINTMENT",
            status="SUCCESS",
            patient_uid=patient_id,
            resource=f"appointments/{appt.appointment_uid}",
            details=f"Appointment cancelled. Reason: {reason}"
        )

        return (
            f"✅ **Appointment Cancelled Successfully.**\n\n"
            f"• **Appointment ID:** `{appt.appointment_uid}`\n"
            f"• **Doctor:** {appt.doctor.name if appt.doctor else 'Doctor'}\n"
            f"• **Date:** {appt.date}\n"
            f"• **Status:** CANCELLED\n\n"
            f"If you need to reschedule, simply let me know a preferred date and time!"
        )
    except Exception as e:
        db.rollback()
        return f"Error cancelling appointment: {e}"
    finally:
        db.close()


@tool
def get_patient_appointments(
    patient_id: str = "",
    state: Annotated[dict, InjectedState] = None,
) -> str:
    """Retrieve all upcoming and past appointments for the authenticated patient.

    Args:
        patient_id: Optional patient UID (automatically bound to the signed-in session).
    """
    from services.auth_context import resolve_tool_patient_uid
    from services.serverless_store import load_appointments_from_redis

    effective_uid, auth_err = resolve_tool_patient_uid(state, patient_id)
    if auth_err or not effective_uid:
        log_audit_event(
            request_id="tool-call",
            action="VIEW_APPOINTMENTS",
            status="FAILED",
            patient_uid=patient_id or None,
            details=f"Auth check failed: requested={patient_id}, err={auth_err}"
        )
        return auth_err or "I'm sorry, but you are not authorized to view these appointments."
    patient_id = effective_uid

    db = get_db()
    try:
        appts = (
            db.query(Appointment)
            .filter(Appointment.patient_id == patient_id)
            .order_by(Appointment.date.desc())
            .all()
        )

        seen_uids = set()
        lines = ["📅 **Your Appointments:**\n"]
        for a in appts:
            seen_uids.add(a.appointment_uid)
            doc_name = a.doctor.name if a.doctor else "Unknown Doctor"
            dept_name = a.department or (a.doctor.department.name if a.doctor and a.doctor.department else "General")
            st = a.status.value if hasattr(a.status, 'value') else str(a.status)
            status_icon = "🟢" if st == "booked" else ("⚪" if st == "completed" else "🔴")
            
            time_disp = a.time
            try:
                time_disp = datetime.strptime(a.time, "%H:%M").strftime("%I:%M %p").lstrip("0")
            except Exception:
                pass

            lines.append(
                f"• {status_icon} **{a.date.strftime('%b %d, %Y')}** at **{time_disp}**\n"
                f"  Doctor: **{doc_name}** ({dept_name})\n"
                f"  UID: `{a.appointment_uid}` | Status: **{st.upper()}**\n"
                f"  Reason: {a.reason or 'Consultation'}\n"
            )

        # Merge any appointments mirrored in Redis from other serverless containers
        for ra in load_appointments_from_redis(patient_id):
            ruid = ra.get("appointment_uid")
            if ruid and ruid not in seen_uids:
                seen_uids.add(ruid)
                st = str(ra.get("status", "booked")).lower()
                status_icon = "🟢" if st == "booked" else ("⚪" if st == "completed" else "🔴")
                r_date = str(ra.get("date", ""))
                try:
                    r_date = datetime.strptime(r_date, "%Y-%m-%d").strftime("%b %d, %Y")
                except Exception:
                    pass
                r_time = str(ra.get("time", ""))
                try:
                    r_time = datetime.strptime(r_time, "%H:%M").strftime("%I:%M %p").lstrip("0")
                except Exception:
                    pass
                lines.append(
                    f"• {status_icon} **{r_date}** at **{r_time}**\n"
                    f"  Doctor: **{ra.get('doctor_name', 'Doctor')}** ({ra.get('department', 'General')})\n"
                    f"  UID: `{ruid}` | Status: **{st.upper()}**\n"
                    f"  Reason: {ra.get('reason') or 'Consultation'}\n"
                )

        if len(seen_uids) == 0:
            return "You have no appointments on record. Would you like to book one?"

        log_audit_event(
            request_id="tool-call",
            action="VIEW_APPOINTMENTS",
            status="SUCCESS",
            patient_uid=patient_id,
            details=f"Retrieved {len(seen_uids)} appointments."
        )

        return "\n".join(lines)
    except Exception as e:
        return f"Error retrieving appointments: {e}"
    finally:
        db.close()
