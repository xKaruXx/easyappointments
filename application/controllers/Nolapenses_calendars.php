<?php defined('BASEPATH') or exit('No direct script access allowed');

/**
 * Nolapenses public calendar hub.
 */
class Nolapenses_calendars extends EA_Controller
{
    public function index(): void
    {
        method('get');

        html_vars([
            'page_title' => 'Calendarios Nolapenses',
            'company_color' => '#004AAD',
            'calendars' => [
                [
                    'name' => 'Ana Maldonado',
                    'description' => 'Turnos odontológicos',
                    'url' => base_url('anamaldonado'),
                ],
            ],
        ]);

        $this->load->view('pages/nolapenses_calendars');
    }
}
