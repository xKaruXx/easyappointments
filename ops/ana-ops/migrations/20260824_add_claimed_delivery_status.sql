BEGIN;

ALTER TABLE ana_appointment_reminders
    DROP CONSTRAINT IF EXISTS ana_appointment_reminders_delivery_status_check;

ALTER TABLE ana_appointment_reminders
    ADD CONSTRAINT ana_appointment_reminders_delivery_status_check
    CHECK (delivery_status IN ('claimed', 'accepted', 'delivered', 'read', 'failed', 'uncertain'));

COMMIT;
