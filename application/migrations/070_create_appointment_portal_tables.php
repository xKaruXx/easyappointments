<?php defined('BASEPATH') or exit('No direct script access allowed');

/* ----------------------------------------------------------------------------
 * Nolapenses appointment confirmation and missing-data portal.
 * ---------------------------------------------------------------------------- */

class Migration_Create_appointment_portal_tables extends EA_Migration
{
    public function up(): void
    {
        if (!$this->db->table_exists('appointment_access_tokens')) {
            $this->dbforge->add_field([
                'id' => ['type' => 'BIGINT', 'constraint' => 20, 'auto_increment' => true],
                'token_hash' => ['type' => 'CHAR', 'constraint' => 64, 'null' => false],
                'appointment_id' => ['type' => 'INT', 'constraint' => 11, 'null' => false],
                'customer_id' => ['type' => 'INT', 'constraint' => 11, 'null' => false],
                'expected_start' => ['type' => 'DATETIME', 'null' => false],
                'expires_at' => ['type' => 'DATETIME', 'null' => false],
                'confirmed_at' => ['type' => 'DATETIME', 'null' => true],
                'data_completed_at' => ['type' => 'DATETIME', 'null' => true],
                'rebooking_requested_at' => ['type' => 'DATETIME', 'null' => true],
                'revoked_at' => ['type' => 'DATETIME', 'null' => true],
                'created_at' => ['type' => 'DATETIME', 'null' => false],
                'updated_at' => ['type' => 'DATETIME', 'null' => false],
            ]);
            $this->dbforge->add_key('id', true);
            $this->dbforge->add_key('token_hash', false, true);
            $this->dbforge->add_key('appointment_id');
            $this->dbforge->add_key('expires_at');
            $this->dbforge->create_table('appointment_access_tokens', true, ['engine' => 'InnoDB']);

            $prefix = $this->db->dbprefix('appointment_access_tokens');
            $appointments = $this->db->dbprefix('appointments');
            $users = $this->db->dbprefix('users');
            $this->db->query("ALTER TABLE `$prefix` ADD CONSTRAINT `appointment_access_tokens_appointment` FOREIGN KEY (`appointment_id`) REFERENCES `$appointments` (`id`) ON DELETE CASCADE ON UPDATE CASCADE");
            $this->db->query("ALTER TABLE `$prefix` ADD CONSTRAINT `appointment_access_tokens_customer` FOREIGN KEY (`customer_id`) REFERENCES `$users` (`id`) ON DELETE CASCADE ON UPDATE CASCADE");
        }

        if (!$this->db->table_exists('appointment_portal_audit')) {
            $this->dbforge->add_field([
                'id' => ['type' => 'BIGINT', 'constraint' => 20, 'auto_increment' => true],
                'access_token_id' => ['type' => 'BIGINT', 'constraint' => 20, 'null' => false],
                'appointment_id' => ['type' => 'INT', 'constraint' => 11, 'null' => false],
                'action' => ['type' => 'VARCHAR', 'constraint' => 64, 'null' => false],
                'result' => ['type' => 'VARCHAR', 'constraint' => 64, 'null' => false],
                'changed_fields' => ['type' => 'TEXT', 'null' => true],
                'request_ip_hash' => ['type' => 'CHAR', 'constraint' => 64, 'null' => true],
                'user_agent_hash' => ['type' => 'CHAR', 'constraint' => 64, 'null' => true],
                'created_at' => ['type' => 'DATETIME', 'null' => false],
            ]);
            $this->dbforge->add_key('id', true);
            $this->dbforge->add_key('access_token_id');
            $this->dbforge->add_key('appointment_id');
            $this->dbforge->add_key('created_at');
            $this->dbforge->create_table('appointment_portal_audit', true, ['engine' => 'InnoDB']);

            $audit = $this->db->dbprefix('appointment_portal_audit');
            $tokens = $this->db->dbprefix('appointment_access_tokens');
            $this->db->query("ALTER TABLE `$audit` ADD CONSTRAINT `appointment_portal_audit_token` FOREIGN KEY (`access_token_id`) REFERENCES `$tokens` (`id`) ON DELETE CASCADE ON UPDATE CASCADE");
        }
    }

    public function down(): void
    {
        if ($this->db->table_exists('appointment_portal_audit')) {
            $this->dbforge->drop_table('appointment_portal_audit');
        }
        if ($this->db->table_exists('appointment_access_tokens')) {
            $this->dbforge->drop_table('appointment_access_tokens');
        }
    }
}
