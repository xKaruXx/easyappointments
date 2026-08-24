<?php defined('BASEPATH') or exit('No direct script access allowed');

/**
 * Public, token-scoped appointment portal for Ana.
 *
 * Tokens are never stored or logged in plaintext. GET is read-only; every
 * mutation requires a CSRF-protected POST and is constrained to one appointment.
 */
class Appointment_portal extends EA_Controller
{
    private ?int $appointment_to_sync = null;

    private const ACTIVE_STATUSES = ['booked', 'confirmed'];
    private const COVERAGE_OPTIONS = [
        'Particular', 'OSDE', 'Sancor', 'Swiss Medical', 'Federada Salud',
        'OMINT', 'Galeno', 'Camioneros', 'DOSPU', 'DOSEP', 'Otra',
    ];

    public function __construct()
    {
        parent::__construct();
        $this->load->model('appointments_model');
        $this->load->model('customers_model');
        $this->load->model('services_model');
        $this->load->model('providers_model');
        $this->load->model('settings_model');
        $this->load->library('synchronization');
    }

    public function index(string $token = ''): void
    {
        method('get');
        $this->secure_response_headers();
        $context = $this->load_context($token, false);
        $this->render($token, $context, (string) request('result'));
    }

    public function update(string $token = ''): void
    {
        method('post');
        $this->secure_response_headers();

        $action = (string) request('action');
        if (!in_array($action, ['confirm', 'save_data', 'request_rebooking'], true)) {
            $this->render($token, $this->load_context($token, false), 'invalid_action');
            return;
        }

        $this->db->trans_begin();
        try {
            $context = $this->load_context($token, true);
            $this->assert_mutable($context);

            $result = match ($action) {
                'confirm' => $this->confirm($context),
                'save_data' => $this->save_missing_data($context),
                'request_rebooking' => $this->request_rebooking($context),
            };

            if ($this->db->trans_status() === false) {
                throw new RuntimeException('The appointment portal transaction failed.');
            }
            $this->db->trans_commit();

            $this->sync_after_commit();

            $fresh = $this->load_context($token, false);
            $this->render($token, $fresh, $result);
        } catch (Throwable $e) {
            $this->db->trans_rollback();
            log_message('error', 'Appointment portal mutation failed: ' . get_class($e));
            $context = $this->load_context($token, false);
            $result = $e instanceof InvalidArgumentException ? 'validation_error' : 'unavailable';
            $this->render($token, $context, $result, $e instanceof InvalidArgumentException ? $e->getMessage() : '');
        }
    }

    private function secure_response_headers(): void
    {
        $this->output
            ->set_header('Cache-Control: no-store, no-cache, must-revalidate, max-age=0')
            ->set_header('Pragma: no-cache')
            ->set_header('X-Robots-Tag: noindex, nofollow, noarchive')
            ->set_header("Content-Security-Policy: default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'self'")
            ->set_header('Referrer-Policy: no-referrer');
    }

    private function token_is_well_formed(string $token): bool
    {
        return preg_match('/^[A-Za-z0-9_-]{40,128}$/', $token) === 1;
    }

    private function load_context(string $token, bool $for_update): array
    {
        if (!$this->token_is_well_formed($token)) {
            return ['valid' => false, 'reason' => 'invalid'];
        }

        $tokens = $this->db->dbprefix('appointment_access_tokens');
        $appointments = $this->db->dbprefix('appointments');
        $users = $this->db->dbprefix('users');
        $services = $this->db->dbprefix('services');
        $hash = hash('sha256', $token);
        $lock = $for_update ? ' FOR UPDATE' : '';
        $sql = "SELECT t.*, a.status appointment_status, a.start_datetime, a.end_datetime,
                       a.id_users_customer, a.id_services, u.first_name, u.last_name,
                       u.email, u.phone_number, u.mobile_number, u.custom_field_1, u.custom_field_2,
                       s.name service_name
                FROM `$tokens` t
                JOIN `$appointments` a ON a.id=t.appointment_id
                JOIN `$users` u ON u.id=t.customer_id AND u.id=a.id_users_customer
                LEFT JOIN `$services` s ON s.id=a.id_services
                WHERE t.token_hash=? LIMIT 1$lock";
        $row = $this->db->query($sql, [$hash])->row_array();
        if (!$row) {
            return ['valid' => false, 'reason' => 'invalid'];
        }

        $row['valid'] = true;
        $row['reason'] = $this->invalid_reason($row);
        $row['missing_fields'] = $this->missing_fields($row);
        $row['confirmed'] = strtolower(trim((string) $row['appointment_status'])) === 'confirmed' || !empty($row['confirmed_at']);
        $row['rebooking_requested'] = !empty($row['rebooking_requested_at']);
        return $row;
    }

    private function invalid_reason(array $row): string
    {
        if (!empty($row['revoked_at'])) {
            return 'revoked';
        }
        if (strtotime((string) $row['expires_at']) <= time()) {
            return 'expired';
        }
        if ((int) $row['customer_id'] !== (int) $row['id_users_customer']) {
            return 'appointment_changed';
        }
        if ((string) $row['expected_start'] !== (string) $row['start_datetime']) {
            return 'appointment_changed';
        }
        if (!in_array(strtolower(trim((string) $row['appointment_status'])), self::ACTIVE_STATUSES, true)) {
            return 'inactive';
        }
        return '';
    }

    private function assert_mutable(array $context): void
    {
        if (empty($context['valid']) || !empty($context['reason'])) {
            throw new RuntimeException('The appointment link is no longer valid.');
        }
    }

    private function missing_fields(array $row): array
    {
        $missing = [];
        if (trim((string) $row['custom_field_1']) === '') {
            $missing[] = 'dni';
        }
        if (trim((string) $row['custom_field_2']) === '') {
            $missing[] = 'coverage';
        }
        if (trim((string) $row['email']) === '') {
            $missing[] = 'email';
        }
        return $missing;
    }

    private function confirm(array $context): string
    {
        if (!empty($context['confirmed'])) {
            $this->audit($context, 'confirm', 'already_confirmed');
            return 'already_confirmed';
        }

        $appointment = $this->appointments_model->find((int) $context['appointment_id']);
        $appointment['status'] = 'Confirmed';
        $this->appointments_model->save($appointment);
        $this->db->where('id', (int) $context['id'])->update('appointment_access_tokens', [
            'confirmed_at' => date('Y-m-d H:i:s'),
            'updated_at' => date('Y-m-d H:i:s'),
        ]);
        $this->audit($context, 'confirm', 'confirmed');

        if (!empty($appointment['id_google_calendar']) || !empty($appointment['id_caldav_calendar'])) {
            $this->appointment_to_sync = (int) $appointment['id'];
        }
        return 'confirmed';
    }

    private function sync_after_commit(): void
    {
        if ($this->appointment_to_sync === null) {
            return;
        }

        try {
            $appointment = $this->appointments_model->find($this->appointment_to_sync);
            $service = $this->services_model->find((int) $appointment['id_services']);
            $provider = $this->providers_model->find((int) $appointment['id_users_provider']);
            $customer = $this->customers_model->find((int) $appointment['id_users_customer']);
            $settings = $this->settings_model->get();
            $this->synchronization->sync_appointment_saved($appointment, $service, $provider, $customer, $settings);
        } catch (Throwable $e) {
            // The committed EasyAppointments state is authoritative. The scheduled
            // calendar sync provides the retry path without holding database locks.
            log_message('error', 'Appointment portal post-commit sync failed: ' . get_class($e));
        }
    }

    private function save_missing_data(array $context): string
    {
        $customer = $this->customers_model->find((int) $context['customer_id']);
        $changed = [];

        if (trim((string) $customer['custom_field_1']) === '') {
            $dni = preg_replace('/\D/', '', (string) request('dni'));
            if ($dni !== '') {
                if (strlen($dni) < 6 || strlen($dni) > 9) {
                    throw new InvalidArgumentException('Revisá el DNI: debe tener entre 6 y 9 números.');
                }
                $duplicate = $this->db->where('custom_field_1', $dni)->where('id !=', (int) $customer['id'])->count_all_results('users');
                if ($duplicate > 0) {
                    throw new InvalidArgumentException('Ese DNI necesita revisión del consultorio antes de guardarse.');
                }
                $customer['custom_field_1'] = $dni;
                $changed[] = 'dni';
            }
        }

        if (trim((string) $customer['custom_field_2']) === '') {
            $coverage = trim((string) request('coverage'));
            if ($coverage !== '') {
                if (!in_array($coverage, self::COVERAGE_OPTIONS, true)) {
                    throw new InvalidArgumentException('Elegí una opción válida de cobertura.');
                }
                if ($coverage === 'Otra') {
                    $other = trim(strip_tags((string) request('coverage_other')));
                    if ($other === '' || mb_strlen($other) > 80) {
                        throw new InvalidArgumentException('Indicá el nombre de la cobertura para que Ana pueda revisarla.');
                    }
                    $coverage = 'Otra: ' . $other;
                }
                $customer['custom_field_2'] = $coverage;
                $changed[] = 'coverage';
            }
        }

        if (trim((string) $customer['email']) === '') {
            $email = trim((string) request('email'));
            if ($email !== '') {
                if (mb_strlen($email) > 254 || filter_var($email, FILTER_VALIDATE_EMAIL) === false) {
                    throw new InvalidArgumentException('Revisá el correo electrónico ingresado.');
                }
                $customer['email'] = $email;
                $changed[] = 'email';
            }
        }

        if (!$changed) {
            $this->audit($context, 'save_data', 'no_changes');
            return 'no_changes';
        }

        $this->customers_model->save($customer);
        $this->db->where('id', (int) $context['id'])->update('appointment_access_tokens', [
            'data_completed_at' => date('Y-m-d H:i:s'),
            'updated_at' => date('Y-m-d H:i:s'),
        ]);
        $this->audit($context, 'save_data', 'saved', $changed);
        return 'data_saved';
    }

    private function request_rebooking(array $context): string
    {
        if ((string) request('confirm_rebooking') !== '1') {
            throw new InvalidArgumentException('Marcá la casilla para confirmar que querés solicitar una reprogramación.');
        }
        if (!empty($context['rebooking_requested_at'])) {
            $this->audit($context, 'request_rebooking', 'already_requested');
            return 'rebooking_already_requested';
        }
        $this->db->where('id', (int) $context['id'])->update('appointment_access_tokens', [
            'rebooking_requested_at' => date('Y-m-d H:i:s'),
            'updated_at' => date('Y-m-d H:i:s'),
        ]);
        $this->audit($context, 'request_rebooking', 'requested');
        return 'rebooking_requested';
    }

    private function audit(array $context, string $action, string $result, array $changed = []): void
    {
        $ip = (string) $this->input->ip_address();
        $ua = (string) $this->input->user_agent();
        $this->db->insert('appointment_portal_audit', [
            'access_token_id' => (int) $context['id'],
            'appointment_id' => (int) $context['appointment_id'],
            'action' => $action,
            'result' => $result,
            'changed_fields' => $changed ? json_encode(array_values($changed)) : null,
            'request_ip_hash' => hash('sha256', $ip . '|' . $context['id']),
            'user_agent_hash' => $ua !== '' ? hash('sha256', $ua) : null,
            'created_at' => date('Y-m-d H:i:s'),
        ]);
    }

    private function render(string $token, array $context, string $result = '', string $error = ''): void
    {
        $this->load->view('pages/appointment_portal', [
            'token' => $token,
            'context' => $context,
            'result' => $result,
            'error' => $error,
            'coverage_options' => self::COVERAGE_OPTIONS,
            'csrf_name' => $this->security->get_csrf_token_name(),
            'csrf_hash' => $this->security->get_csrf_hash(),
        ]);
    }
}
