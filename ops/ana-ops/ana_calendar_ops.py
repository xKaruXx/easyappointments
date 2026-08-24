#!/usr/bin/env python3
"""
Ana calendar/reminder operations.

Modes:
  sync                    Run EasyAppointments -> Google/Google -> EA native sync.
  send-reminders           Send day-before WhatsApp confirmation reminders.
  alert-no-response        Alert Ana for pending confirmations not answered by cutoff.
  dry-run-all              Run sync + reminder + no-response in dry-run mode.
  process-rebooking-outreach Send queued day-block contacts and alert Ana.

Security: this script reads secrets from local env files but never prints them.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

EA_DIR = Path(os.environ.get("EA_DIR", "/home/salini/research/repos/easyappointments"))
N8N_PG_CONTAINER = os.environ.get("N8N_PG_CONTAINER", "n8n-postgres")
N8N_DB_USER = os.environ.get("N8N_DB_USER", "n8n")
N8N_DB_NAME = os.environ.get("N8N_DB_NAME", "n8n")
EVOLUTION_DIR = Path(os.environ.get("EVOLUTION_DIR", "/opt/nolapenses/evolution"))
EVOLUTION_URL = os.environ.get("EVOLUTION_URL", "http://127.0.0.1:8080")
EVOLUTION_INSTANCE = os.environ.get("EVOLUTION_INSTANCE", "Ana-Maldonado")
ANA_ALERT_JID = os.environ.get("ANA_ALERT_JID", "")  # Prefer exact inbound @lid when known.
ANA_ALERT_NUMBER = re.sub(r"\D", "", os.environ.get("ANA_ALERT_NUMBER", "5492665068339"))
CARLOS_REPORT_JID = os.environ.get("CARLOS_REPORT_JID", "")
CARLOS_REPORT_NUMBER = re.sub(r"\D", "", os.environ.get("CARLOS_REPORT_NUMBER", ""))
REMINDER_CUTOFF_HOUR = int(os.environ.get("ANA_REMINDER_NO_RESPONSE_CUTOFF_HOUR", "18"))
SEND_MAX_ATTEMPTS = max(1, min(3, int(os.environ.get("ANA_SEND_MAX_ATTEMPTS", "2"))))
JOB_LOCK_FILE = Path(os.environ.get("ANA_CALENDAR_OPS_LOCK", "/tmp/ana-calendar-ops.lock"))
TOOLS_DB = Path(os.environ.get("ANA_TOOLS_DB", "/opt/nolapenses/ana-agent-tools/data/ana_tools.db"))
TZ = dt.timezone(dt.timedelta(hours=-3), name="America/Argentina/Buenos_Aires")

REMINDER_TYPE = "day_before_confirmation"
ACTIVE_APPOINTMENT_STATUSES = frozenset({"booked", "confirmed"})
DELIVERY_STATUSES = frozenset({"accepted", "delivered", "read", "failed", "uncertain"})
EXTRA_HOLIDAYS = os.environ.get("ANA_EXTRA_HOLIDAYS", "")
APPOINTMENT_PORTAL_BASE_URL = os.environ.get(
    "ANA_APPOINTMENT_PORTAL_BASE_URL",
    "https://calendario.nolapenses.com.ar/turno",
).rstrip("/")
APPOINTMENT_PORTAL_RETENTION_DAYS = max(30, min(730, int(os.environ.get("ANA_APPOINTMENT_PORTAL_RETENTION_DAYS", "180"))))

REMINDER_TEXT = """Estimado paciente, te recuerdo tu turno {cuando} a las {hora} hs.
Podés confirmar tu asistencia desde este enlace seguro:
{portal_url}

También podés responder CONFIRMO por este medio.

Si no recibimos confirmación, el turno queda pendiente de revisión por el consultorio; no se libera automáticamente.

Te agradezco tu comprensión 🌸
Te envío un cordial saludo 🙌🏽"""


def run(cmd: list[str], *, cwd: Path | None = None, input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        input=input_text,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=check,
    )


def log(msg: str) -> None:
    print(f"[{dt.datetime.now(TZ).isoformat(timespec='seconds')}] {msg}")


def load_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data
    for raw in path.read_text(errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def n8n_psql(sql: str) -> str:
    cp = run([
        "docker", "exec", "-i", N8N_PG_CONTAINER,
        "psql", "-q", "-U", N8N_DB_USER, "-d", N8N_DB_NAME, "-t", "-A", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-c", sql,
    ])
    return cp.stdout


def ea_mysql(sql: str) -> str:
    shell = (
        "DB=${MYSQL_DATABASE:-easyappointments}; "
        "USER=${MYSQL_USER:-root}; "
        "PASS=${MYSQL_PASSWORD:-$MYSQL_ROOT_PASSWORD}; "
        "CFG=$(mktemp); chmod 600 \"$CFG\"; "
        "trap 'rm -f \"$CFG\"' EXIT; "
        "printf '[client]\\nuser=%s\\npassword=%s\\n' \"$USER\" \"$PASS\" > \"$CFG\"; "
        "mysql --defaults-extra-file=\"$CFG\" --default-character-set=utf8mb4 "
        "--batch --raw --skip-column-names \"$DB\""
    )
    cp = run(["docker", "compose", "exec", "-T", "mysql", "sh", "-lc", shell], cwd=EA_DIR, input_text=sql)
    return cp.stdout


def record_run(job: str, status: str, details: dict | None = None, error: str | None = None) -> None:
    details_json = json.dumps(details or {}, ensure_ascii=False).replace("'", "''")
    err = "NULL" if not error else "'" + error.replace("'", "''")[:2000] + "'"
    sql = f"INSERT INTO ana_ops_runs(job_name,status,finished_at,details,error) VALUES ('{job}','{status}',now(),'{details_json}'::jsonb,{err});"
    try:
        n8n_psql(sql)
    except Exception as e:
        log(f"WARN could not record run {job}: {e}")


def run_sync(dry_run: bool = False) -> int:
    log("starting EasyAppointments console sync")
    if dry_run:
        log("DRY-RUN sync: would reconcile confirmations and run php index.php console sync")
        record_run("ea_google_sync", "dry_run", {"command": "reconcile + php index.php console sync"})
        return 0
    cleanup_expired_portal_tokens()
    stale_claims = recover_stale_reminder_claims()
    reconciliation = reconcile_confirmation_states()
    reconciliation["stale_claims_marked_uncertain"] = stale_claims
    cp = run(["docker", "compose", "exec", "-T", "php-fpm", "php", "index.php", "console", "sync"], cwd=EA_DIR, check=False)
    status = "ok" if cp.returncode == 0 else "error"
    details = {"returncode": cp.returncode, "stdout_tail": cp.stdout[-1000:], "confirmation_reconciliation": reconciliation}
    record_run("ea_google_sync", status, details, cp.stderr[-2000:] if cp.returncode else None)
    if cp.returncode != 0:
        log("sync failed; stderr redacted-length=" + str(len(cp.stderr)))
    else:
        log("sync ok")
    return cp.returncode


def get_evolution_key() -> str:
    env = load_env_file(EVOLUTION_DIR / ".env")
    return env.get("AUTHENTICATION_API_KEY") or env.get("AUTHENTICATION_APIKEY") or env.get("API_KEY") or ""


def send_whatsapp(to: str, text: str, *, dry_run: bool = False) -> tuple[bool, str]:
    to = str(to).strip()
    if not to:
        return False, "missing_destination"
    if dry_run:
        return True, "dry_run"
    key = get_evolution_key()
    if not key:
        return False, "missing_evolution_key"
    url = f"{EVOLUTION_URL.rstrip('/')}/message/sendText/{EVOLUTION_INSTANCE}"
    payload = {"number": to, "text": text, "delay": 800, "linkPreview": False}
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json", "apikey": key})
    for attempt in range(1, SEND_MAX_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                body = r.read().decode(errors="replace")
                try:
                    obj = json.loads(body)
                    msg_id = obj.get("key", {}).get("id") or obj.get("id") or obj.get("messageId") or "accepted"
                except Exception:
                    msg_id = "accepted"
                # A 2xx only proves provider acceptance. Delivery requires a receipt.
                return 200 <= r.status < 300, msg_id
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")[:500]
            if exc.code == 429 and attempt < SEND_MAX_ATTEMPTS:
                time.sleep(min(attempt, 2))
                continue
            if 500 <= exc.code < 600:
                return False, f"uncertain:http_{exc.code}"
            return False, f"http_{exc.code}:{body}"
        except Exception as exc:
            # A timeout/connection loss can occur after remote acceptance. Never retry it
            # automatically because doing so could duplicate a patient message.
            return False, f"uncertain:{type(exc).__name__}"
    return False, "failed:attempt_limit"


def delivery_status_for_send(ok: bool, result: str) -> str:
    if ok:
        return "accepted"
    return "uncertain" if str(result).startswith("uncertain:") else "failed"


def safe_preaccept_failure(error: str) -> bool:
    value = str(error or "")
    if value in {"missing_patient_phone", "missing_destination", "portal_token_failed"}:
        return True
    match = re.match(r"http_(\d+):", value)
    return bool(match and int(match.group(1)) == 429)


def normalize_receipt_status(raw_status: str) -> str | None:
    value = re.sub(r"[^a-z]", "", str(raw_status or "").lower())
    aliases = {
        "accepted": "accepted", "serverack": "accepted", "pending": "accepted",
        "delivered": "delivered", "deliveryack": "delivered",
        "read": "read", "readack": "read", "played": "read",
        "failed": "failed", "error": "failed",
        "uncertain": "uncertain",
    }
    return aliases.get(value)


def delivery_transition_allowed(current: str, new: str) -> bool:
    if current == new:
        return True
    allowed = {
        "accepted": {"delivered", "read", "failed", "uncertain"},
        "delivered": {"read"},
        "uncertain": {"accepted", "delivered", "read", "failed"},
        "failed": set(), "read": set(),
    }
    return new in allowed.get(current, set())


def apply_delivery_receipt(message_id: str, raw_status: str, error: str = "") -> bool:
    """Apply an Evolution receipt idempotently without allowing state downgrades."""
    status = normalize_receipt_status(raw_status)
    if not message_id or status not in DELIVERY_STATUSES:
        return False
    msg = str(message_id).replace("'", "''")[:512]
    err = str(error).replace("'", "''")[:1500]
    prior = {
        "accepted": "('uncertain')",
        "delivered": "('accepted','uncertain')",
        "read": "('accepted','delivered','uncertain')",
        "failed": "('accepted','uncertain')",
        "uncertain": "('accepted')",
    }[status]
    timestamp = {
        "accepted": "accepted_at=COALESCE(accepted_at,now()),",
        "delivered": "delivered_at=COALESCE(delivered_at,now()),",
        "read": "delivered_at=COALESCE(delivered_at,now()), read_at=COALESCE(read_at,now()),",
        "failed": "failed_at=COALESCE(failed_at,now()),",
        "uncertain": "",
    }[status]
    n8n_psql(
        "UPDATE ana_appointment_reminders SET "
        f"delivery_status='{status}', {timestamp} last_error='{err}', updated_at=now() "
        f"WHERE whatsapp_message_id='{msg}' AND delivery_status IN {prior};"
    )
    return True


def clean_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if not digits:
        return ""
    if digits.startswith("549"):
        return digits
    if digits.startswith("54"):
        return digits
    # Argentina/San Luis local fallback; keep conservative.
    if len(digits) == 10 and digits.startswith("266"):
        return "549" + digits
    return digits


def blocklist_candidates(raw: str) -> list[str]:
    digits = clean_phone(raw)
    if not digits:
        return []
    candidates = {digits}
    if digits.startswith("549"):
        candidates.add("54" + digits[3:])
    elif digits.startswith("54"):
        candidates.add("549" + digits[2:])
    return sorted(candidates)


def blocked_contact(raw: str) -> bool:
    candidates = blocklist_candidates(raw)
    if not candidates:
        return False
    quoted = ",".join("'" + value + "'" for value in candidates)
    out = n8n_psql(
        "SELECT 1 FROM ana_bot_blocklist "
        f"WHERE active=true AND canonical_phone IN ({quoted}) LIMIT 1;"
    )
    return bool(out.strip())


def easter_sunday(year: int) -> dt.date:
    """Gregorian Easter (Meeus/Jones/Butcher), used for Carnival and Good Friday."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return dt.date(year, month, day)


def argentina_holidays(year: int) -> set[dt.date]:
    """National non-working days plus explicitly configured local/tourism holidays."""
    easter = easter_sunday(year)
    days = {
        dt.date(year, 1, 1), dt.date(year, 3, 24), dt.date(year, 4, 2),
        dt.date(year, 5, 1), dt.date(year, 5, 25), dt.date(year, 6, 20),
        dt.date(year, 7, 9), dt.date(year, 8, 17), dt.date(year, 10, 12),
        dt.date(year, 11, 20), dt.date(year, 12, 8), dt.date(year, 12, 25),
        easter - dt.timedelta(days=48), easter - dt.timedelta(days=47),
        easter - dt.timedelta(days=2),
    }
    # Tourism/non-working bridge days are decreed per year. Keep known 2026 dates here; the env
    # override extends or corrects the calendar without changing code.
    if year == 2026:
        days.update({dt.date(2026, 3, 23), dt.date(2026, 7, 10), dt.date(2026, 12, 7)})
    for raw in EXTRA_HOLIDAYS.split(","):
        try:
            value = dt.date.fromisoformat(raw.strip())
        except ValueError:
            continue
        if value.year == year:
            days.add(value)
    return days


def is_business_day(value: dt.date) -> bool:
    return value.weekday() < 5 and value not in argentina_holidays(value.year)


def appointment_is_active(status: str) -> bool:
    return str(status or "").strip().lower() in ACTIVE_APPOINTMENT_STATUSES


def response_deadline_for(target_appointment_date: dt.date) -> dt.datetime:
    """Cutoff on the prior business day, including Monday/holiday spans."""
    day = target_appointment_date - dt.timedelta(days=1)
    while not is_business_day(day):
        day -= dt.timedelta(days=1)
    return dt.datetime.combine(day, dt.time(REMINDER_CUTOFF_HOUR), tzinfo=TZ)


def reminder_target_date(today: dt.date | None = None) -> dt.date | None:
    """Target at 10:00: next business day; Friday→Monday, Saturday contingency, never Sunday/holiday."""
    today = today or dt.datetime.now(TZ).date()
    if today.weekday() == 6 or (today.weekday() < 5 and not is_business_day(today)):
        return None
    candidate = today + dt.timedelta(days=1)
    while not is_business_day(candidate):
        candidate += dt.timedelta(days=1)
    return candidate


def reminder_when_text(target: dt.date, today: dt.date | None = None) -> str:
    today = today or dt.datetime.now(TZ).date()
    if target == today + dt.timedelta(days=1):
        return "de mañana"
    weekdays = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
    return f"del {weekdays[target.weekday()]} {target.strftime('%d/%m')}"


def appointment_bounds(day: dt.date) -> tuple[str, str]:
    return f"{day} 00:00:00", f"{day} 23:59:59"


def fetch_appointments_for_date(day: dt.date) -> list[dict]:
    start, end = appointment_bounds(day)
    sql = f"""
SELECT a.id, a.id_users_customer, a.start_datetime, a.end_datetime, COALESCE(s.name,''), COALESCE(u.first_name,''), COALESCE(u.last_name,''), COALESCE(u.mobile_number,''), COALESCE(u.phone_number,''), COALESCE(u.custom_field_1,''), COALESCE(a.status,'')
FROM ea_appointments a
JOIN ea_users u ON u.id = a.id_users_customer
LEFT JOIN ea_services s ON s.id = a.id_services
WHERE a.is_unavailability = 0
  AND a.id_users_provider = 2
  AND LOWER(COALESCE(a.status,'')) IN ('booked','confirmed')
  AND a.start_datetime >= '{start}'
  AND a.start_datetime <= '{end}'
ORDER BY a.start_datetime;
"""
    rows = []
    for line in ea_mysql(sql).splitlines():
        cols = line.split("\t")
        if len(cols) < 11:
            continue
        aid, customer_id, st, en, service, first, last, mobile, phone, dni, status = cols[:11]
        patient_phone = clean_phone(mobile or phone)
        rows.append({
            "appointment_id": int(aid), "customer_id": int(customer_id), "start": st, "end": en, "service": service,
            "patient_name": (first + " " + last).strip(), "patient_phone": patient_phone,
            "dni": dni, "status": status,
        })
    return rows


def revalidate_appointment(appt: dict) -> dict | None:
    """Read the authoritative appointment immediately before outbound delivery."""
    aid = int(appt["appointment_id"])
    expected_start = str(appt["start"]).replace("'", "''")
    sql = f"""
SELECT a.id, a.id_users_customer, DATE_FORMAT(a.start_datetime,'%Y-%m-%d %H:%i:%s'),
       DATE_FORMAT(a.end_datetime,'%Y-%m-%d %H:%i:%s'), COALESCE(s.name,''),
       COALESCE(u.first_name,''), COALESCE(u.last_name,''),
       COALESCE(u.mobile_number,''), COALESCE(u.phone_number,''),
       COALESCE(u.custom_field_1,''), COALESCE(a.status,'')
FROM ea_appointments a JOIN ea_users u ON u.id=a.id_users_customer
LEFT JOIN ea_services s ON s.id=a.id_services
WHERE a.id={aid} AND a.is_unavailability=0 AND a.id_users_provider=2
  AND a.start_datetime='{expected_start}' LIMIT 1;
"""
    raw = ea_mysql(sql).strip()
    if not raw:
        return None
    cols = raw.splitlines()[-1].split("\t")
    if len(cols) < 11 or not appointment_is_active(cols[10]):
        return None
    return {
        "appointment_id": int(cols[0]), "customer_id": int(cols[1]), "start": cols[2], "end": cols[3],
        "service": cols[4], "patient_name": (cols[5] + " " + cols[6]).strip(),
        "patient_phone": clean_phone(cols[7] or cols[8]), "dni": cols[9], "status": cols[10],
    }


def create_appointment_portal_url(appt: dict, *, dry_run: bool = False) -> str:
    """Issue a single-appointment opaque token without storing its plaintext value."""
    if dry_run:
        return APPOINTMENT_PORTAL_BASE_URL + "/DRY_RUN_TOKEN_NOT_PERSISTED"
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    appointment_id = int(appt["appointment_id"])
    customer_id = int(appt["customer_id"])
    expected_start = str(appt["start"]).replace("'", "''")
    # A retry gets a fresh URL; old unconfirmed URLs for the exact occurrence are revoked.
    ea_mysql(f"""
START TRANSACTION;
UPDATE ea_appointment_access_tokens
SET revoked_at=COALESCE(revoked_at,NOW()), updated_at=NOW()
WHERE appointment_id={appointment_id} AND expected_start='{expected_start}'
  AND revoked_at IS NULL AND confirmed_at IS NULL;
INSERT INTO ea_appointment_access_tokens
(token_hash,appointment_id,customer_id,expected_start,expires_at,created_at,updated_at)
VALUES ('{token_hash}',{appointment_id},{customer_id},'{expected_start}','{expected_start}',NOW(),NOW());
COMMIT;
""")
    return f"{APPOINTMENT_PORTAL_BASE_URL}/{token}"


def cleanup_expired_portal_tokens() -> None:
    """Apply bounded privacy retention; audit rows cascade with their token."""
    days = int(APPOINTMENT_PORTAL_RETENTION_DAYS)
    ea_mysql(
        "DELETE FROM ea_appointment_access_tokens "
        f"WHERE created_at < DATE_SUB(NOW(), INTERVAL {days} DAY) "
        "AND (expires_at < NOW() OR revoked_at IS NOT NULL);"
    )


def reconcile_confirmation_states() -> dict[str, int]:
    """Converge web/WhatsApp confirmation ledgers using exact appointment occurrence keys."""
    counters = {"portal_confirmed": 0, "portal_rebooking": 0, "whatsapp_confirmed": 0}
    raw = ea_mysql("""
SELECT appointment_id, DATE_FORMAT(expected_start,'%Y-%m-%d %H:%i:%s'),
       DATE_FORMAT(confirmed_at,'%Y-%m-%d %H:%i:%s'),
       DATE_FORMAT(rebooking_requested_at,'%Y-%m-%d %H:%i:%s')
FROM ea_appointment_access_tokens
WHERE revoked_at IS NULL AND (confirmed_at IS NOT NULL OR rebooking_requested_at IS NOT NULL);
""")
    for line in raw.splitlines():
        cols = line.split("\t")
        if len(cols) < 4:
            continue
        appointment_id = int(cols[0])
        expected_start = cols[1].replace("'", "''")
        confirmed_at = "" if cols[2] in {"", "NULL"} else cols[2]
        rebooking_at = "" if cols[3] in {"", "NULL"} else cols[3]
        latest_is_rebooking = bool(rebooking_at) and (not confirmed_at or rebooking_at >= confirmed_at)
        if latest_is_rebooking:
            changed = n8n_psql(
                "UPDATE ana_appointment_reminders SET status='reschedule_requested', "
                "response_text='Reprogramación solicitada desde enlace seguro', response_at=now(), updated_at=now() "
                f"WHERE appointment_id={appointment_id} AND appointment_start='{expected_start}' "
                "AND status IN ('pending','confirmed','reschedule_requested','cancel_requested') "
                "AND (status <> 'reschedule_requested' OR response_text IS DISTINCT FROM "
                "'Reprogramación solicitada desde enlace seguro') RETURNING 1;"
            )
            counters["portal_rebooking"] += len(changed.splitlines())
        elif confirmed_at:
            changed = n8n_psql(
                "UPDATE ana_appointment_reminders SET status='confirmed', response_text='Confirmado desde enlace seguro', "
                "response_at=COALESCE(response_at,now()), updated_at=now() "
                f"WHERE appointment_id={appointment_id} AND appointment_start='{expected_start}' "
                "AND status IN ('pending','confirmed','reschedule_requested','cancel_requested') "
                "AND (status <> 'confirmed' OR response_text IS DISTINCT FROM "
                "'Confirmado desde enlace seguro') RETURNING 1;"
            )
            counters["portal_confirmed"] += len(changed.splitlines())

    confirmed_rows = n8n_psql(
        "SELECT appointment_id, to_char(appointment_start,'YYYY-MM-DD HH24:MI:SS') "
        "FROM ana_appointment_reminders WHERE status='confirmed';"
    )
    for line in confirmed_rows.splitlines():
        cols = line.split("\t")
        if len(cols) < 2:
            continue
        appointment_id = int(cols[0])
        expected_start = cols[1].replace("'", "''")
        ea_mysql(
            "UPDATE ea_appointments SET status='Confirmed', update_datetime=NOW() "
            f"WHERE id={appointment_id} AND start_datetime='{expected_start}' AND LOWER(COALESCE(status,''))='booked';"
        )
        counters["whatsapp_confirmed"] += 1
    return counters


def fetch_tomorrow_appointments() -> list[dict]:
    """Compatibility helper for manual diagnostics."""
    return fetch_appointments_for_date(dt.datetime.now(TZ).date() + dt.timedelta(days=1))


def reminder_exists(appointment_id: int, appointment_start: str = "") -> bool:
    start = str(appointment_start).replace("'", "''")
    start_clause = f" AND appointment_start='{start}'" if start else ""
    out = n8n_psql(
        "SELECT 1 FROM ana_appointment_reminders "
        f"WHERE appointment_id={int(appointment_id)}{start_clause} "
        f"AND reminder_type='{REMINDER_TYPE}' AND delivery_status IN ('accepted','delivered','read','uncertain') LIMIT 1;"
    )
    return bool(out.strip())


def reminder_retry_allowed(appointment_id: int, appointment_start: str) -> bool:
    start = str(appointment_start).replace("'", "''")
    out = n8n_psql(
        "SELECT CASE WHEN COUNT(*)=0 THEN 1 ELSE MAX(CASE WHEN delivery_status='failed' "
        f"AND retryable=true AND send_attempts < {SEND_MAX_ATTEMPTS} THEN 1 ELSE 0 END) END "
        "FROM ana_appointment_reminders "
        f"WHERE appointment_id={int(appointment_id)} AND appointment_start='{start}' "
        f"AND reminder_type='{REMINDER_TYPE}';"
    )
    return out.strip() == "1"


def missing_phone_admin_alert_sent(appointment_id: int) -> bool:
    out = n8n_psql(
        "SELECT 1 FROM ana_admin_alert_deliveries "
        f"WHERE appointment_id={int(appointment_id)} AND alert_type='missing_patient_phone' LIMIT 1;"
    )
    return bool(out.strip())


def record_missing_phone_admin_alert(appointment_ids: list[int], message_id: str) -> None:
    if not appointment_ids:
        return
    safe_message_id = str(message_id or "").replace("'", "''")[:512]
    values = ",".join(
        f"({int(value)},'missing_patient_phone',now(),'{safe_message_id}')"
        for value in appointment_ids
    )
    n8n_psql(
        "INSERT INTO ana_admin_alert_deliveries "
        "(appointment_id,alert_type,sent_at,whatsapp_message_id) VALUES "
        f"{values} ON CONFLICT (appointment_id,alert_type) DO NOTHING;"
    )


def missing_phone_alert_text(day: dt.date, rows: list[dict]) -> str:
    lines = [
        f"Ana, estos turnos del {day.strftime('%d/%m/%Y')} no pudieron recibir el pedido de confirmación porque no tienen número de teléfono cargado:",
        "",
    ]
    for row in rows:
        time_text = str(row.get("start") or "")[11:16]
        lines.append(f"• {time_text} — {row.get('patient_name') or 'Paciente'} ({row.get('service') or 'turno'})")
    lines += ["", "Necesitan revisión manual y cargar un teléfono válido para poder avisarles."]
    return "\n".join(lines)


def claim_reminder(appt: dict, target_date: dt.date) -> bool:
    """Claim one appointment occurrence before any external send."""
    appointment_id = int(appt["appointment_id"])
    start = str(appt["start"]).replace("'", "''")
    updated = n8n_psql(
        "UPDATE ana_appointment_reminders SET delivery_status='claimed', retryable=false, "
        "last_error=NULL, updated_at=now() "
        f"WHERE appointment_id={appointment_id} AND appointment_start='{start}' "
        f"AND reminder_type='{REMINDER_TYPE}' AND delivery_status='failed' AND retryable=true "
        f"AND send_attempts < {SEND_MAX_ATTEMPTS} RETURNING id;"
    )
    if updated.strip():
        return True

    phone = str(appt.get("patient_phone") or "").replace("'", "''")
    patient_name = str(appt.get("patient_name") or "").replace("'", "''")
    end = str(appt.get("end") or "").replace("'", "''")
    service = str(appt.get("service") or "").replace("'", "''")
    deadline = response_deadline_for(target_date).strftime("%Y-%m-%d %H:%M:%S%z")
    inserted = n8n_psql(f"""
INSERT INTO ana_appointment_reminders
(appointment_id, reminder_type, patient_phone, patient_name, appointment_start, appointment_end,
 service_name, status, target_appointment_date, response_deadline, delivery_status,
 send_attempts, retryable, created_at, updated_at)
VALUES ({appointment_id}, '{REMINDER_TYPE}', '{phone}', '{patient_name}', '{start}', '{end}',
 '{service}', 'pending', '{target_date.isoformat()}', '{deadline}', 'claimed', 0, false, now(), now())
ON CONFLICT (appointment_id, appointment_start, reminder_type) DO NOTHING
RETURNING id;
""")
    return bool(inserted.strip())


def recover_stale_reminder_claims() -> int:
    """Fail closed after a crash: ambiguous claims are never auto-resent."""
    rows = n8n_psql("""
UPDATE ana_appointment_reminders
SET delivery_status='uncertain', retryable=false,
    last_error='stale_claim_no_automatic_retry', updated_at=now()
WHERE reminder_type='day_before_confirmation' AND delivery_status='claimed'
  AND updated_at < now() - interval '15 minutes'
RETURNING id;
""")
    return len(rows.splitlines())


def upsert_reminder(appt: dict, *, sent: bool, msg_id: str = "", error: str = "") -> None:
    patient_name = appt["patient_name"].replace("'", "''")
    service = appt["service"].replace("'", "''")
    phone = appt["patient_phone"].replace("'", "''")
    msg = msg_id.replace("'", "''")[:512]
    err = error.replace("'", "''")[:1500]
    target_date = dt.datetime.strptime(appt["start"][:10], "%Y-%m-%d").date()
    deadline = response_deadline_for(target_date).isoformat()
    delivery_status = delivery_status_for_send(sent, error or msg_id)
    accepted_sql = "now()" if delivery_status == "accepted" else "NULL"
    failed_sql = "now()" if delivery_status == "failed" else "NULL"
    # status tracks the patient's confirmation; delivery_status tracks transport.
    sql = f"""
INSERT INTO ana_appointment_reminders
(appointment_id, reminder_type, patient_phone, patient_name, appointment_start, appointment_end,
 service_name, status, sent_at, whatsapp_message_id, last_error, updated_at,
 target_appointment_date, response_deadline, delivery_status, accepted_at, failed_at, send_attempts, retryable)
VALUES ({appt['appointment_id']}, '{REMINDER_TYPE}', '{phone}', '{patient_name}', '{appt['start']}',
 '{appt['end']}', '{service}', 'pending', {accepted_sql}, '{msg}', '{err}', now(),
 '{target_date.isoformat()}', '{deadline}', '{delivery_status}', {accepted_sql}, {failed_sql}, 1,
 {'true' if safe_preaccept_failure(error) else 'false'})
ON CONFLICT (appointment_id, appointment_start, reminder_type) DO UPDATE SET
  patient_phone=EXCLUDED.patient_phone,
  patient_name=EXCLUDED.patient_name,
  appointment_end=EXCLUDED.appointment_end,
  service_name=EXCLUDED.service_name,
  target_appointment_date=EXCLUDED.target_appointment_date,
  response_deadline=EXCLUDED.response_deadline,
  delivery_status=CASE WHEN ana_appointment_reminders.delivery_status IN ('delivered','read')
                       THEN ana_appointment_reminders.delivery_status ELSE EXCLUDED.delivery_status END,
  status=CASE WHEN ana_appointment_reminders.status IN ('confirmed','cancelled') THEN ana_appointment_reminders.status ELSE EXCLUDED.status END,
  sent_at=COALESCE(ana_appointment_reminders.sent_at, EXCLUDED.sent_at),
  accepted_at=COALESCE(ana_appointment_reminders.accepted_at, EXCLUDED.accepted_at),
  failed_at=COALESCE(ana_appointment_reminders.failed_at, EXCLUDED.failed_at),
  whatsapp_message_id=COALESCE(NULLIF(ana_appointment_reminders.whatsapp_message_id,''), EXCLUDED.whatsapp_message_id),
  last_error=EXCLUDED.last_error,
  retryable=EXCLUDED.retryable,
  send_attempts=ana_appointment_reminders.send_attempts + 1,
  updated_at=now();
"""
    n8n_psql(sql)


def send_reminders(dry_run: bool = False) -> int:
    # Always sync before reminder lookup.
    sync_rc = run_sync(dry_run=dry_run)
    if sync_rc != 0 and not dry_run:
        record_run("ana_day_before_reminders", "blocked", {"reason": "sync_failed"}, "sync_failed")
        return sync_rc
    target_date = reminder_target_date()
    if target_date is None:
        details = {"appointments": 0, "sent": 0, "skipped": 0, "blocked": 0, "failed": 0, "missing_phone": 0, "admin_missing_phone_alert_sent": 0, "dry_run": dry_run, "reason": "non_sending_day"}
        record_run("ana_day_before_reminders", "ok", details)
        log(f"reminders skipped {details}")
        return 0
    appts = fetch_appointments_for_date(target_date)
    stale_claims = 0 if dry_run else recover_stale_reminder_claims()
    sent_count = 0
    skipped = 0
    blocked = 0
    failed = 0
    missing_phone_rows: list[dict] = []
    for appt in appts:
        if not appointment_is_active(appt.get("status", "")):
            skipped += 1
            continue
        if reminder_exists(appt["appointment_id"], appt["start"]):
            skipped += 1
            continue
        if not reminder_retry_allowed(appt["appointment_id"], appt["start"]):
            skipped += 1
            continue
        if not appt["patient_phone"]:
            failed += 1
            if not dry_run:
                upsert_reminder(appt, sent=False, error="missing_patient_phone")
            if dry_run or not missing_phone_admin_alert_sent(appt["appointment_id"]):
                missing_phone_rows.append(appt)
            continue
        if blocked_contact(appt["patient_phone"]):
            blocked += 1
            continue
        if not dry_run:
            live = revalidate_appointment(appt)
            if live is None:
                skipped += 1
                continue
            appt = live
            if not appt["patient_phone"] or blocked_contact(appt["patient_phone"]):
                blocked += 1
                continue
            if not claim_reminder(appt, target_date):
                skipped += 1
                continue
        start_dt = dt.datetime.strptime(appt["start"], "%Y-%m-%d %H:%M:%S")
        try:
            portal_url = create_appointment_portal_url(appt, dry_run=dry_run)
        except Exception:
            failed += 1
            if not dry_run:
                upsert_reminder(appt, sent=False, error="portal_token_failed")
            continue
        text = REMINDER_TEXT.format(
            cuando=reminder_when_text(target_date),
            hora=start_dt.strftime("%H:%M"),
            portal_url=portal_url,
        )
        ok, msg_id = send_whatsapp(appt["patient_phone"], text, dry_run=dry_run)
        if ok:
            sent_count += 1
            if not dry_run:
                upsert_reminder(appt, sent=True, msg_id=msg_id)
        else:
            failed += 1
            if not dry_run:
                upsert_reminder(appt, sent=False, error=msg_id)
    admin_missing_phone_alert_sent = 0
    missing_phone_alert_failed = 0
    if missing_phone_rows:
        ok, admin_message_id = send_whatsapp(
            alert_destination(),
            missing_phone_alert_text(target_date, missing_phone_rows),
            dry_run=dry_run,
        )
        if ok:
            admin_missing_phone_alert_sent = len(missing_phone_rows)
            if not dry_run:
                record_missing_phone_admin_alert(
                    [row["appointment_id"] for row in missing_phone_rows],
                    admin_message_id,
                )
        else:
            missing_phone_alert_failed = 1
    details = {
        "target_date": target_date.isoformat(), "appointments": len(appts), "sent": sent_count,
        "skipped": skipped, "blocked": blocked, "failed": failed,
        "missing_phone": sum(not row["patient_phone"] for row in appts),
        "admin_missing_phone_alert_sent": admin_missing_phone_alert_sent,
        "missing_phone_alert_failed": missing_phone_alert_failed,
        "stale_claims_marked_uncertain": stale_claims,
        "dry_run": dry_run,
    }
    status = "ok" if failed == 0 and missing_phone_alert_failed == 0 else "partial"
    record_run("ana_day_before_reminders", status, details)
    log(f"reminders done {details}")
    return 0 if status == "ok" else 2


def pending_no_response_rows() -> list[dict]:
    reconcile_confirmation_states()
    sql = """
SELECT id, appointment_id, patient_phone, COALESCE(patient_name,''), appointment_start::text,
       COALESCE(service_name,''), delivery_status, status
FROM ana_appointment_reminders
WHERE reminder_type='day_before_confirmation'
  AND appointment_start > (now() AT TIME ZONE 'America/Argentina/Buenos_Aires')
  AND ana_alert_sent_at IS NULL
  AND (
    (status='pending' AND delivery_status IN ('delivered','read') AND response_deadline <= now())
    OR status='reschedule_requested'
  )
ORDER BY response_deadline NULLS FIRST, appointment_start;
"""
    rows = []
    for line in n8n_psql(sql).splitlines():
        cols = line.split("\t")
        if len(cols) < 8:
            continue
        rows.append({"id": int(cols[0]), "appointment_id": int(cols[1]), "phone": cols[2], "name": cols[3], "start": cols[4], "service": cols[5], "delivery_status": cols[6], "status": cols[7], "kind": "rebooking" if cols[7] == "reschedule_requested" else "no_response"})
    return rows


def alert_destination() -> str:
    return ANA_ALERT_JID.strip() or (ANA_ALERT_NUMBER + "@s.whatsapp.net" if ANA_ALERT_NUMBER else "")


def carlos_report_destination() -> str:
    return CARLOS_REPORT_JID.strip() or (CARLOS_REPORT_NUMBER + "@s.whatsapp.net" if CARLOS_REPORT_NUMBER else "")


def operational_report_findings() -> tuple[list[dict], str]:
    reminder_sql = """
SELECT finding, count(*)::text, COALESCE(min(target_appointment_date)::text,'') FROM (
  SELECT CASE
    WHEN delivery_status='accepted' AND accepted_at < now()-interval '15 minutes' THEN 'accepted_without_delivery'
    WHEN delivery_status='failed' THEN 'send_failed'
    WHEN delivery_status='uncertain' THEN 'uncertain'
    WHEN status='pending' AND response_deadline <= now() THEN 'deadline_expired'
  END finding, target_appointment_date
  FROM ana_appointment_reminders
  WHERE (delivery_status='accepted' AND accepted_at < now()-interval '15 minutes')
     OR delivery_status IN ('failed','uncertain')
     OR (status='pending' AND response_deadline <= now())
) findings GROUP BY finding ORDER BY finding;
"""
    rows = []
    for line in n8n_psql(reminder_sql).splitlines():
        cols = line.split("\t")
        if len(cols) >= 2:
            rows.append({"finding": cols[0], "count": int(cols[1]), "oldest_date": cols[2] if len(cols) > 2 else ""})
    sync_status = n8n_psql(
        "SELECT COALESCE(status,'unknown') FROM ana_ops_runs WHERE job_name='ea_google_sync' "
        "ORDER BY finished_at DESC NULLS LAST, id DESC LIMIT 1;"
    ).strip() or "missing"
    return rows, sync_status


def operational_report_text(rows: list[dict], sync_status: str = "ok") -> str:
    counts: dict[str, int] = {}
    for row in rows:
        finding = row.get("finding") or row.get("delivery_status") or "pending"
        counts[finding] = counts.get(finding, 0) + int(row.get("count", 1))
    lines = ["Carlos, hay recordatorios de agenda que requieren revisión:", ""]
    labels = {
        "accepted_without_delivery": "aceptados pero todavía sin constancia de entrega",
        "accepted": "aceptados pero todavía sin constancia de entrega",
        "send_failed": "con envío fallido", "failed": "con envío fallido",
        "uncertain": "con resultado de envío incierto",
        "deadline_expired": "con plazo de respuesta vencido", "pending": "con plazo de respuesta vencido",
    }
    for key, count in sorted(counts.items()):
        lines.append(f"• {count} {labels.get(key, 'pendientes')}")
    if sync_status not in {"ok", "dry_run"}:
        lines.append("• La última sincronización de agenda necesita revisión.")
    lines += ["", "No se realizó ninguna liberación ni cambio automático de turnos."]
    return "\n".join(lines)


def operational_report_fingerprint(rows: list[dict], sync_status: str) -> str:
    normalized = sorted(
        (str(row.get("finding") or ""), int(row.get("count", 0)), str(row.get("oldest_date") or ""))
        for row in rows
    )
    return hashlib.sha256(
        json.dumps({"rows": normalized, "sync_status": sync_status}, sort_keys=True).encode()
    ).hexdigest()


def send_operational_report(dry_run: bool = False) -> int:
    rows, sync_status = operational_report_findings()
    if not rows and sync_status in {"ok", "dry_run"}:
        return 0
    fingerprint = operational_report_fingerprint(rows, sync_status)
    if not dry_run:
        previous = n8n_psql(
            "SELECT COALESCE(details->>'fingerprint','') FROM ana_ops_runs "
            "WHERE job_name='ana_operational_report' AND status='ok' "
            "AND COALESCE(details->>'dry_run','false')='false' "
            "ORDER BY finished_at DESC NULLS LAST,id DESC LIMIT 1;"
        ).strip()
        if previous == fingerprint:
            return 0
    destination = carlos_report_destination()
    if not destination:
        record_run("ana_operational_report", "blocked", {"findings": len(rows)}, "missing_carlos_report_destination")
        return 4
    ok, message_id = send_whatsapp(destination, operational_report_text(rows, sync_status), dry_run=dry_run)
    record_run(
        "ana_operational_report",
        "dry_run" if dry_run and ok else ("ok" if ok else "error"),
        {"findings": len(rows), "dry_run": dry_run, "fingerprint": fingerprint},
        None if ok else message_id,
    )
    return 0 if ok else 3


def alert_no_response(dry_run: bool = False) -> int:
    rows = pending_no_response_rows()
    if not rows:
        record_run("ana_no_response_alert", "ok", {"pending": 0, "dry_run": dry_run})
        log("no pending no-response alerts")
        return 0
    no_response = [r for r in rows if r.get("kind", "no_response") == "no_response"]
    rebooking = [r for r in rows if r.get("kind") == "rebooking"]
    lines = []
    if rebooking:
        lines += ["Ana, estos pacientes solicitaron reprogramar su turno desde el enlace:", ""]
        for r in rebooking:
            when = dt.datetime.strptime(r["start"][:19], "%Y-%m-%d %H:%M:%S").strftime("%d/%m a las %H:%M")
            lines.append(f"• {when} — {r['name'] or 'Paciente'} ({r['service'] or 'turno'})")
        lines += ["", "Los turnos siguen reservados; no se canceló ni liberó ningún horario."]
    if no_response:
        if lines:
            lines += [""]
        lines += ["Estos pacientes todavía no confirmaron sus próximos turnos:", ""]
        for r in no_response:
            when = dt.datetime.strptime(r["start"][:19], "%Y-%m-%d %H:%M:%S").strftime("%d/%m a las %H:%M")
            lines.append(f"• {when} — {r['name'] or 'Paciente'} ({r['service'] or 'turno'})")
        lines += ["", "Conviene revisarlos por si querés liberar o reacomodar esos horarios."]
    ok, msg_id = send_whatsapp(alert_destination(), "\n".join(lines), dry_run=dry_run)
    if ok:
        if not dry_run:
            ids = ",".join(str(r["id"]) for r in rows)
            n8n_psql(f"UPDATE ana_appointment_reminders SET ana_alert_sent_at=now(), updated_at=now() WHERE id IN ({ids});")
        record_run("ana_no_response_alert", "ok", {"pending": len(rows), "message_id": msg_id, "dry_run": dry_run})
        log(f"alerted Ana for {len(rows)} pending confirmations")
        return 0
    record_run("ana_no_response_alert", "error", {"pending": len(rows), "dry_run": dry_run}, msg_id)
    log("failed alerting Ana: " + msg_id[:120])
    return 3


def tools_db() -> sqlite3.Connection:
    connection = sqlite3.connect(TOOLS_DB, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=15000")
    return connection


def mark_outreach(campaign_id: int, status: str, *, message_id: str = "", error: str = "") -> None:
    connection = tools_db()
    connection.execute(
        "UPDATE rebooking_campaigns SET status=?, whatsapp_message_id=?, last_error=?, updated_at=? WHERE id=?",
        (status, message_id[:512] or None, error[:1500] or None, dt.datetime.now(TZ).isoformat(), campaign_id),
    )
    connection.commit()
    connection.close()


def claim_queued_outreach() -> list[dict]:
    connection = tools_db()
    connection.execute("BEGIN IMMEDIATE")
    rows = connection.execute(
        """SELECT r.id,r.block_id,r.appointment_id,r.patient_name,r.patient_phone,r.service_name,r.service_id,
                  r.original_start,r.original_end,r.original_fingerprint_json,r.outreach_text,d.block_date
             FROM rebooking_campaigns r JOIN day_blocks d ON d.id=r.block_id
            WHERE r.status='queued' ORDER BY d.block_date,r.original_start,r.id LIMIT 50"""
    ).fetchall()
    ids = [int(row["id"]) for row in rows]
    if ids:
        placeholders = ",".join("?" for _ in ids)
        connection.execute(
            f"UPDATE rebooking_campaigns SET status='sending',updated_at=? WHERE status='queued' AND id IN ({placeholders})",
            (dt.datetime.now(TZ).isoformat(), *ids),
        )
    connection.commit()
    connection.close()
    return [dict(row) for row in rows]


def live_appointment_for_outreach(appointment_id: int) -> dict | None:
    appointment_id = int(appointment_id)
    sql = f"""SELECT JSON_OBJECT(
      'id',a.id,'start',DATE_FORMAT(a.start_datetime,'%Y-%m-%d %H:%i:%s'),
      'end',DATE_FORMAT(a.end_datetime,'%Y-%m-%d %H:%i:%s'),'status',a.status,
      'customerId',a.id_users_customer,'providerId',a.id_users_provider,'serviceId',a.id_services,
      'phone',COALESCE(NULLIF(u.mobile_number,''),NULLIF(u.phone_number,''),''))
    FROM ea_appointments a LEFT JOIN ea_users u ON u.id=a.id_users_customer
    WHERE a.id={appointment_id} LIMIT 1;"""
    raw = ea_mysql(sql).strip()
    if not raw:
        return None
    return json.loads(raw.splitlines()[-1])


def outreach_source_matches(row: dict, live: dict | None) -> bool:
    if not live or "cancel" in str(live.get("status", "")).lower():
        return False
    try:
        expected = json.loads(row.get("original_fingerprint_json") or "{}")
    except json.JSONDecodeError:
        return False
    for key in ("id", "start", "end", "customerId", "providerId", "serviceId", "status"):
        if str(live.get(key, "")) != str(expected.get(key, "")):
            return False
    live_phone = re.sub(r"\D", "", str(live.get("phone") or ""))
    expected_phone = re.sub(r"\D", "", str(row.get("patient_phone") or ""))
    return bool(live_phone and expected_phone and set(blocklist_candidates(live_phone)) & set(blocklist_candidates(expected_phone)))


def recover_stale_outreach() -> int:
    cutoff = (dt.datetime.now(TZ) - dt.timedelta(minutes=15)).isoformat()
    connection = tools_db()
    cursor = connection.execute(
        """UPDATE rebooking_campaigns
              SET status='send_failed',last_error='stale_sending_state_requires_manual_review',updated_at=?
            WHERE status='sending' AND updated_at<?""",
        (dt.datetime.now(TZ).isoformat(), cutoff),
    )
    connection.commit()
    count = cursor.rowcount
    connection.close()
    return count


def pending_block_summaries() -> list[dict]:
    connection = tools_db()
    blocks = connection.execute(
        """SELECT d.id,d.block_date,d.reason
             FROM day_blocks d
            WHERE d.status='verified' AND d.ana_summary_sent_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM rebooking_campaigns r WHERE r.block_id=d.id AND r.status IN ('queued','sending'))
            ORDER BY d.block_date,d.id"""
    ).fetchall()
    result = []
    for block in blocks:
        campaigns = connection.execute(
            """SELECT patient_name,original_start,service_name,status,last_error
                 FROM rebooking_campaigns WHERE block_id=? ORDER BY original_start,id""",
            (block["id"],),
        ).fetchall()
        result.append({**dict(block), "campaigns": [dict(row) for row in campaigns]})
    connection.close()
    return result


def outreach_summary_text(block: dict) -> str:
    rows = block["campaigns"]
    contacted = sum(row["status"] in ("contacted", "rescheduled") for row in rows)
    lines = [f"Bloqueo de agenda — {block['block_date'][8:10]}/{block['block_date'][5:7]}/{block['block_date'][:4]}", ""]
    if not rows:
        lines.append("El día quedó bloqueado y no tenía turnos existentes.")
    else:
        lines.append(f"Turnos existentes: {len(rows)}. Contactados por WhatsApp: {contacted}.")
    missing = [row for row in rows if row["status"] == "missing_phone"]
    if missing:
        lines += ["", "No pude iniciar la reagendación de estos turnos porque no tienen número de teléfono:"]
        for row in missing:
            lines.append(f"• {row['original_start'][11:16]} — {row['patient_name']} ({row['service_name']})")
    failed = [row for row in rows if row["status"] in ("send_failed", "suppressed", "source_changed")]
    if failed:
        lines += ["", "También requieren revisión manual:"]
        for row in failed:
            reason = "contacto bloqueado" if row["status"] == "suppressed" else ("el turno cambió o ya no existe" if row["status"] == "source_changed" else "falló el envío")
            lines.append(f"• {row['original_start'][11:16]} — {row['patient_name']}: {reason}")
    pending = [row for row in rows if row["status"] == "contacted"]
    if pending:
        lines += ["", f"Quedaron {len(pending)} conversaciones pendientes de acordar un nuevo horario."]
    return "\n".join(lines)


def mark_block_summary_sent(block_id: int) -> None:
    connection = tools_db()
    connection.execute("UPDATE day_blocks SET ana_summary_sent_at=? WHERE id=?", (dt.datetime.now(TZ).isoformat(), block_id))
    connection.commit()
    connection.close()


def process_rebooking_outreach(dry_run: bool = False) -> int:
    if dry_run:
        return 0
    if not TOOLS_DB.exists():
        record_run("ana_rebooking_outreach", "blocked", {"reason": "tools_db_missing", "dry_run": dry_run})
        log("rebooking outreach blocked: tools DB missing")
        return 4
    stale = 0 if dry_run else recover_stale_outreach()
    queued = claim_queued_outreach() if not dry_run else []
    contacted = suppressed = failed = 0
    for row in queued:
        try:
            if not outreach_source_matches(row, live_appointment_for_outreach(row["appointment_id"])):
                failed += 1
                mark_outreach(row["id"], "source_changed", error="authoritative_appointment_changed_or_missing")
                continue
            if blocked_contact(row["patient_phone"]):
                suppressed += 1
                mark_outreach(row["id"], "suppressed", error="contact_blocklisted")
                continue
            ok, message_id = send_whatsapp(row["patient_phone"], row["outreach_text"], dry_run=False)
            if ok:
                contacted += 1
                mark_outreach(row["id"], "contacted", message_id=message_id)
            else:
                failed += 1
                mark_outreach(row["id"], "send_failed", error=message_id)
        except Exception as exc:
            failed += 1
            try:
                mark_outreach(row["id"], "send_failed", error=f"worker_error:{type(exc).__name__}")
            except Exception:
                pass
    alerts = alert_failures = 0
    summaries = pending_block_summaries() if not dry_run else []
    for block in summaries:
        try:
            ok, message_id = send_whatsapp(alert_destination(), outreach_summary_text(block), dry_run=False)
            if ok:
                alerts += 1
                mark_block_summary_sent(block["id"])
            else:
                alert_failures += 1
        except Exception:
            alert_failures += 1
    if not dry_run and not queued and not summaries and stale == 0:
        return 0
    details = {"queued": len(queued), "contacted": contacted, "suppressed": suppressed, "failed": failed, "stale": stale, "ana_alerts": alerts, "ana_alert_failures": alert_failures, "dry_run": dry_run}
    status = "ok" if failed == 0 and alert_failures == 0 and stale == 0 else "partial"
    record_run("ana_rebooking_outreach", status, details)
    log(f"rebooking outreach done {details}")
    return 0 if status == "ok" else 2


def _dispatch_mode(args: argparse.Namespace) -> int:
    if args.mode == "sync":
        return run_sync(dry_run=args.dry_run)
    if args.mode == "send-reminders":
        return send_reminders(dry_run=args.dry_run)
    if args.mode == "alert-no-response":
        return alert_no_response(dry_run=args.dry_run)
    if args.mode == "operational-report":
        return send_operational_report(dry_run=args.dry_run)
    if args.mode == "process-rebooking-outreach":
        return process_rebooking_outreach(dry_run=args.dry_run)
    if args.mode == "dry-run-all":
        rc1 = run_sync(dry_run=True)
        rc2 = send_reminders(dry_run=True)
        rc3 = alert_no_response(dry_run=True)
        return max(rc1, rc2, rc3)
    return 1


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["sync", "send-reminders", "alert-no-response", "operational-report", "process-rebooking-outreach", "dry-run-all"])
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    JOB_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with JOB_LOCK_FILE.open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"another ana-calendar-ops execution is active; skipping {args.mode}")
            return 75
        try:
            return _dispatch_mode(args)
        except Exception as exc:
            # Cron gets a stable non-zero result; no raw technical exception is sent to Ana.
            record_run(args.mode, "error", {"worker": "ana_calendar_ops"}, type(exc).__name__)
            log(f"job failed safely: {type(exc).__name__}")
            return 70


if __name__ == "__main__":
    raise SystemExit(main())
