import importlib.util
import io
import pathlib
import sys
import unittest
import datetime as dt
from unittest.mock import Mock, patch

MODULE_PATH = pathlib.Path(__file__).with_name("ana_calendar_ops.py")
spec = importlib.util.spec_from_file_location("ana_calendar_ops", MODULE_PATH)
ops = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(ops)


def appointment(phone="5492665111111"):
    return {
        "appointment_id": 999001,
        "customer_id": 999002,
        "start": "2026-08-12 10:00:00",
        "end": "2026-08-12 10:30:00",
        "service": "Consulta",
        "patient_name": "Paciente de prueba",
        "patient_phone": phone,
        "dni": "",
        "status": "booked",
    }


class AnaCalendarOpsTests(unittest.TestCase):
    def test_only_explicit_active_appointment_states_are_remindable(self):
        self.assertTrue(ops.appointment_is_active("booked"))
        self.assertTrue(ops.appointment_is_active("Confirmed"))
        for status in ("cancelled", "deleted", "no-show", ""):
            self.assertFalse(ops.appointment_is_active(status), status)

    def test_response_deadline_is_previous_business_day_for_monday(self):
        deadline = ops.response_deadline_for(dt.date(2026, 8, 24))
        self.assertEqual(deadline.date(), dt.date(2026, 8, 21))
        self.assertEqual(deadline.hour, ops.REMINDER_CUTOFF_HOUR)

    def test_response_deadline_skips_holiday_and_weekend(self):
        with patch.object(ops, "argentina_holidays", return_value={dt.date(2026, 8, 24)}):
            deadline = ops.response_deadline_for(dt.date(2026, 8, 25))
        self.assertEqual(deadline.date(), dt.date(2026, 8, 21))

    def test_2xx_is_accepted_not_delivered(self):
        self.assertEqual(ops.delivery_status_for_send(True, "wamid-1"), "accepted")

    def test_receipt_statuses_are_normalized_without_downgrading(self):
        self.assertEqual(ops.normalize_receipt_status("DELIVERY_ACK"), "delivered")
        self.assertEqual(ops.normalize_receipt_status("READ"), "read")
        self.assertFalse(ops.delivery_transition_allowed("read", "delivered"))
        self.assertTrue(ops.delivery_transition_allowed("accepted", "delivered"))

    def test_receipt_update_targets_message_id_and_durable_states(self):
        with patch.object(ops, "n8n_psql") as sql:
            self.assertTrue(ops.apply_delivery_receipt("wamid-1", "read"))
        statement = sql.call_args.args[0]
        self.assertIn("whatsapp_message_id='wamid-1'", statement)
        self.assertIn("delivery_status='read'", statement)
        self.assertIn("'accepted'", statement)
        self.assertIn("'delivered'", statement)

    def test_operational_report_uses_separate_carlos_destination(self):
        with (
            patch.object(ops, "CARLOS_REPORT_JID", "authorized@lid"),
            patch.object(ops, "CARLOS_REPORT_NUMBER", ""),
            patch.object(ops, "ANA_ALERT_JID", "ana@lid"),
        ):
            self.assertEqual(ops.carlos_report_destination(), "authorized@lid")

    def test_operational_report_is_silent_without_findings(self):
        with (
            patch.object(ops, "operational_report_findings", return_value=([], "ok")),
            patch.object(ops, "send_whatsapp") as send,
            patch.object(ops, "record_run") as record,
        ):
            self.assertEqual(ops.send_operational_report(), 0)
        send.assert_not_called()
        record.assert_not_called()

    def test_reminder_dedupe_includes_start_and_type(self):
        with patch.object(ops, "n8n_psql", return_value="1\n") as sql:
            self.assertTrue(ops.reminder_exists(44, "2026-08-24 10:00:00"))
        statement = sql.call_args.args[0]
        self.assertIn("appointment_id=44", statement)
        self.assertIn("appointment_start='2026-08-24 10:00:00'", statement)

    def test_pending_query_uses_persisted_expired_deadline(self):
        with patch.object(ops, "n8n_psql", return_value="") as sql:
            self.assertEqual(ops.pending_no_response_rows(), [])
        statement = sql.call_args.args[0]
        self.assertIn("response_deadline <= now()", statement)
        self.assertIn("status='reschedule_requested'", statement)
        self.assertNotIn("interval '1 day'", statement)

    def test_rebooking_request_alerts_ana_without_cancelling(self):
        row = {
            "id": 7, "appointment_id": 44, "name": "Paciente Prueba",
            "start": "2026-09-01 10:00:00", "service": "Consulta",
            "kind": "rebooking",
        }
        with (
            patch.object(ops, "pending_no_response_rows", return_value=[row]),
            patch.object(ops, "send_whatsapp", return_value=(True, "dry-run")) as send,
            patch.object(ops, "record_run"),
            patch.object(ops, "log"),
        ):
            self.assertEqual(ops.alert_no_response(dry_run=True), 0)
        text = send.call_args.args[1]
        self.assertIn("solicitaron reprogramar", text)
        self.assertIn("siguen reservados", text)
        self.assertNotIn("cancelado ningún", text.lower())

    def test_operational_report_is_for_carlos_and_nontechnical(self):
        text = ops.operational_report_text([
            {"name": "Paciente", "start": "2026-08-24 10:00:00", "service": "Consulta", "delivery_status": "failed"},
            {"name": "Otra", "start": "2026-08-24 11:00:00", "service": "Control", "delivery_status": "accepted"},
        ])
        self.assertIn("Carlos", text)
        self.assertIn("requieren revisión", text)
        self.assertNotRegex(text.lower(), r"api|http|sql|n8n|evolution|traceback")

    def test_safe_retry_classification_excludes_ambiguous_failures(self):
        self.assertTrue(ops.safe_preaccept_failure("http_429:limited"))
        self.assertFalse(ops.safe_preaccept_failure("http_503:unavailable"))
        self.assertTrue(ops.safe_preaccept_failure("portal_token_failed"))
        self.assertFalse(ops.safe_preaccept_failure("uncertain:TimeoutError"))
        self.assertFalse(ops.safe_preaccept_failure("http_400:bad request"))

    def test_http_5xx_is_uncertain_and_never_retried(self):
        error = ops.urllib.error.HTTPError(
            "https://example.invalid", 503, "unavailable", {}, io.BytesIO(b"unavailable")
        )
        with (
            patch.object(ops, "get_evolution_key", return_value="test-key"),
            patch.object(ops.urllib.request, "urlopen", side_effect=error) as request,
            patch.object(ops.time, "sleep") as sleep,
        ):
            ok, result = ops.send_whatsapp("5492665000000", "Prueba")
        self.assertFalse(ok)
        self.assertEqual(result, "uncertain:http_503")
        self.assertEqual(request.call_count, 1)
        sleep.assert_not_called()

    def test_mysql_password_is_not_exposed_in_client_argv(self):
        completed = Mock(stdout="ok")
        with patch.object(ops, "run", return_value=completed) as runner:
            self.assertEqual(ops.ea_mysql("SELECT 1;"), "ok")
        shell = runner.call_args.args[0][-1]
        self.assertIn("--defaults-extra-file", shell)
        self.assertNotIn('-p"$PASS"', shell)
        self.assertIn("chmod 600", shell)

    def test_durable_claim_is_created_before_external_send(self):
        with patch.object(ops, "n8n_psql", side_effect=["", "17"]) as pg:
            claimed = ops.claim_reminder(appointment(), dt.date(2026, 8, 12))
        self.assertTrue(claimed)
        self.assertIn("delivery_status='claimed'", pg.call_args_list[0].args[0])
        self.assertIn("'claimed'", pg.call_args_list[1].args[0])
        self.assertIn("ON CONFLICT", pg.call_args_list[1].args[0])

    def test_existing_claim_prevents_duplicate_send(self):
        with patch.object(ops, "n8n_psql", side_effect=["", ""]) as pg:
            claimed = ops.claim_reminder(appointment(), dt.date(2026, 8, 12))
        self.assertFalse(claimed)
        self.assertEqual(pg.call_count, 2)

    def test_stale_claim_becomes_uncertain_without_retry(self):
        with patch.object(ops, "n8n_psql", return_value="1\n2") as pg:
            self.assertEqual(ops.recover_stale_reminder_claims(), 2)
        statement = pg.call_args.args[0]
        self.assertIn("delivery_status='uncertain'", statement)
        self.assertIn("retryable=false", statement)
        self.assertIn("15 minutes", statement)

    def test_portal_token_plaintext_is_not_persisted(self):
        token = "A" * 43
        with (
            patch.object(ops.secrets, "token_urlsafe", return_value=token),
            patch.object(ops, "ea_mysql", return_value="") as mysql,
        ):
            url = ops.create_appointment_portal_url(appointment())
        statement = mysql.call_args.args[0]
        self.assertTrue(url.endswith("/" + token))
        self.assertNotIn(token, statement)
        self.assertIn(ops.hashlib.sha256(token.encode()).hexdigest(), statement)
        self.assertIn("START TRANSACTION", statement)
        self.assertIn("COMMIT", statement)
        self.assertIn("appointment_id=999001", statement)
        self.assertIn("999002", statement)

    def test_portal_token_retention_is_bounded_and_only_deletes_inactive_tokens(self):
        with (
            patch.object(ops, "APPOINTMENT_PORTAL_RETENTION_DAYS", 180),
            patch.object(ops, "ea_mysql") as mysql,
        ):
            ops.cleanup_expired_portal_tokens()
        statement = mysql.call_args.args[0]
        self.assertIn("INTERVAL 180 DAY", statement)
        self.assertIn("expires_at < NOW() OR revoked_at IS NOT NULL", statement)
        self.assertIn("created_at <", statement)

    def test_reminder_contains_secure_portal_url_and_whatsapp_fallback(self):
        live = appointment()
        with (
            patch.object(ops, "run_sync", return_value=0),
            patch.object(ops, "fetch_appointments_for_date", return_value=[live]),
            patch.object(ops, "reminder_target_date", return_value=dt.date(2026, 8, 12)),
            patch.object(ops, "recover_stale_reminder_claims", return_value=0),
            patch.object(ops, "reminder_exists", return_value=False),
            patch.object(ops, "reminder_retry_allowed", return_value=True),
            patch.object(ops, "blocked_contact", return_value=False),
            patch.object(ops, "revalidate_appointment", return_value=live),
            patch.object(ops, "claim_reminder", return_value=True) as claim,
            patch.object(ops, "create_appointment_portal_url", return_value="https://calendario.nolapenses.com.ar/turno/test-token"),
            patch.object(ops, "send_whatsapp", return_value=(True, "message-id")) as send,
            patch.object(ops, "upsert_reminder"),
            patch.object(ops, "record_run"),
            patch.object(ops, "log"),
        ):
            self.assertEqual(ops.send_reminders(dry_run=False), 0)
        text = send.call_args.args[1]
        claim.assert_called_once_with(live, dt.date(2026, 8, 12))
        self.assertIn("https://calendario.nolapenses.com.ar/turno/test-token", text)
        self.assertIn("CONFIRMO", text)

    def test_reconciliation_prefers_latest_rebooking_after_confirmation(self):
        with patch.object(
            ops,
            "ea_mysql",
            return_value="999001\t2026-09-01 10:00:00\t2026-08-31 10:05:00\t2026-08-31 10:06:00",
        ), patch.object(ops, "n8n_psql", side_effect=["1", ""]) as pg:
            result = ops.reconcile_confirmation_states()
        self.assertIn("status='reschedule_requested'", pg.call_args_list[0].args[0])
        self.assertIn("IS DISTINCT FROM", pg.call_args_list[0].args[0])
        self.assertEqual(result["portal_rebooking"], 1)

    def test_reconciliation_prefers_latest_confirmation_after_rebooking(self):
        with patch.object(
            ops,
            "ea_mysql",
            return_value="999001\t2026-09-01 10:00:00\t2026-08-31 10:07:00\t2026-08-31 10:06:00",
        ), patch.object(ops, "n8n_psql", side_effect=["1", ""]) as pg:
            result = ops.reconcile_confirmation_states()
        self.assertIn("status='confirmed'", pg.call_args_list[0].args[0])
        self.assertIn("IS DISTINCT FROM", pg.call_args_list[0].args[0])
        self.assertEqual(result["portal_confirmed"], 1)

    def test_changed_or_cancelled_appointment_is_revalidated_before_send(self):
        with (
            patch.object(ops, "run_sync", return_value=0),
            patch.object(ops, "fetch_appointments_for_date", return_value=[appointment()]),
            patch.object(ops, "reminder_target_date", return_value=dt.date(2026, 8, 12)),
            patch.object(ops, "recover_stale_reminder_claims", return_value=0),
            patch.object(ops, "reminder_exists", return_value=False),
            patch.object(ops, "reminder_retry_allowed", return_value=True),
            patch.object(ops, "blocked_contact", return_value=False),
            patch.object(ops, "revalidate_appointment", return_value=None) as revalidate,
            patch.object(ops, "send_whatsapp") as send,
            patch.object(ops, "record_run"),
            patch.object(ops, "log"),
        ):
            self.assertEqual(ops.send_reminders(dry_run=False), 0)
        revalidate.assert_called_once()
        send.assert_not_called()

    def test_friday_targets_monday_at_the_regular_run(self):
        self.assertEqual(
            ops.reminder_target_date(dt.date(2026, 8, 21)),
            dt.date(2026, 8, 24),
        )

    def test_holiday_monday_moves_monday_appointments_to_friday_reminder(self):
        with patch.object(ops, "argentina_holidays", return_value={dt.date(2026, 8, 24)}):
            self.assertEqual(
                ops.reminder_target_date(dt.date(2026, 8, 21)),
                dt.date(2026, 8, 25),
            )

    def test_saturday_is_last_contingency_for_monday(self):
        self.assertEqual(
            ops.reminder_target_date(dt.date(2026, 8, 22)),
            dt.date(2026, 8, 24),
        )

    def test_sunday_run_does_not_send_reminders(self):
        self.assertIsNone(ops.reminder_target_date(dt.date(2026, 8, 23)))

    def test_friday_reminder_names_monday_instead_of_saying_tomorrow(self):
        self.assertEqual(
            ops.reminder_when_text(dt.date(2026, 8, 24), dt.date(2026, 8, 21)),
            "del lunes 24/08",
        )

    def test_normal_day_keeps_tomorrow_wording(self):
        self.assertEqual(
            ops.reminder_when_text(dt.date(2026, 8, 19), dt.date(2026, 8, 18)),
            "de mañana",
        )

    def test_invalid_utf8_subprocess_output_is_replaced_not_crashed(self):
        result = ops.run([
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(bytes([0xe1]))",
        ])
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout)

    def test_argentina_mobile_blocklist_candidates_include_both_forms(self):
        self.assertEqual(
            set(ops.blocklist_candidates("+54 9 266 511-1111")),
            {"5492665111111", "542665111111"},
        )

    def test_blocked_contact_is_never_sent_or_persisted(self):
        record = Mock()
        with (
            patch.object(ops, "run_sync", return_value=0),
            patch.object(ops, "fetch_appointments_for_date", return_value=[appointment()]),
            patch.object(ops, "reminder_target_date", return_value=dt.date(2026, 8, 12)),
            patch.object(ops, "recover_stale_reminder_claims", return_value=0),
            patch.object(ops, "reminder_exists", return_value=False),
            patch.object(ops, "reminder_retry_allowed", return_value=True),
            patch.object(ops, "blocked_contact", return_value=True),
            patch.object(ops, "send_whatsapp") as send,
            patch.object(ops, "upsert_reminder") as upsert,
            patch.object(ops, "record_run", record),
            patch.object(ops, "log"),
        ):
            self.assertEqual(ops.send_reminders(dry_run=False), 0)
        send.assert_not_called()
        upsert.assert_not_called()
        details = record.call_args.args[2]
        self.assertEqual(details["blocked"], 1)
        self.assertEqual(details["sent"], 0)

    def test_dry_run_never_persists_reminder(self):
        record = Mock()
        with (
            patch.object(ops, "run_sync", return_value=0),
            patch.object(ops, "fetch_appointments_for_date", return_value=[appointment()]),
            patch.object(ops, "reminder_target_date", return_value=dt.date(2026, 8, 12)),
            patch.object(ops, "recover_stale_reminder_claims", return_value=0),
            patch.object(ops, "reminder_exists", return_value=False),
            patch.object(ops, "reminder_retry_allowed", return_value=True),
            patch.object(ops, "blocked_contact", return_value=False),
            patch.object(ops, "send_whatsapp", return_value=(True, "dry_run")) as send,
            patch.object(ops, "upsert_reminder") as upsert,
            patch.object(ops, "record_run", record),
            patch.object(ops, "log"),
        ):
            self.assertEqual(ops.send_reminders(dry_run=True), 0)
        send.assert_called_once()
        self.assertTrue(send.call_args.kwargs["dry_run"])
        upsert.assert_not_called()
        self.assertTrue(record.call_args.args[2]["dry_run"])

    def test_missing_phone_is_reported_to_ana_without_patient_send(self):
        missing = appointment(phone="")
        record = Mock()
        with (
            patch.object(ops, "run_sync", return_value=0),
            patch.object(ops, "fetch_appointments_for_date", return_value=[missing]),
            patch.object(ops, "reminder_target_date", return_value=dt.date(2026, 8, 24)),
            patch.object(ops, "recover_stale_reminder_claims", return_value=0),
            patch.object(ops, "reminder_exists", return_value=False),
            patch.object(ops, "reminder_retry_allowed", return_value=True),
            patch.object(ops, "missing_phone_admin_alert_sent", return_value=False),
            patch.object(ops, "upsert_reminder") as upsert,
            patch.object(ops, "send_whatsapp", return_value=(True, "ana-alert")) as send,
            patch.object(ops, "record_missing_phone_admin_alert") as record_admin_alert,
            patch.object(ops, "record_run", record),
            patch.object(ops, "log"),
        ):
            self.assertEqual(ops.send_reminders(dry_run=False), 2)
        upsert.assert_called_once_with(missing, sent=False, error="missing_patient_phone")
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], ops.alert_destination())
        self.assertIn("no tienen número de teléfono", send.call_args.args[1])
        self.assertNotRegex(send.call_args.args[1].lower(), r"evolution|n8n|api|nodo|workflow")
        record_admin_alert.assert_called_once_with([missing["appointment_id"]], "ana-alert")
        self.assertEqual(record.call_args.args[2]["missing_phone"], 1)
        self.assertEqual(record.call_args.args[2]["admin_missing_phone_alert_sent"], 1)

    def test_no_response_dry_run_does_not_mark_alerted(self):
        row = {
            "id": 1,
            "appointment_id": 2,
            "phone": "5492665111111",
            "name": "Paciente",
            "start": "2026-08-12 10:00:00",
            "service": "Consulta",
        }
        with (
            patch.object(ops, "pending_no_response_rows", return_value=[row]),
            patch.object(ops, "send_whatsapp", return_value=(True, "dry_run")),
            patch.object(ops, "n8n_psql") as sql,
            patch.object(ops, "record_run"),
            patch.object(ops, "log"),
        ):
            self.assertEqual(ops.alert_no_response(dry_run=True), 0)
        sql.assert_not_called()


if __name__ == "__main__":
    unittest.main()
