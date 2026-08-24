<!doctype html>
<html lang="es">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Gestionar turno · Ana Maldonado</title>
    <style>
        :root { color-scheme: light; --blue:#155eef; --ink:#172033; --muted:#667085; --line:#dfe5ee; --ok:#067647; --warn:#b54708; --bg:#f5f7fb; }
        * { box-sizing:border-box; }
        body { margin:0; background:var(--bg); color:var(--ink); font:16px/1.45 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
        main { width:min(100% - 24px, 640px); margin:32px auto; }
        .card { background:#fff; border:1px solid var(--line); border-radius:20px; box-shadow:0 12px 32px rgba(16,24,40,.08); padding:24px; margin-bottom:16px; }
        .brand { color:var(--blue); font-weight:800; letter-spacing:.01em; }
        h1 { font-size:1.65rem; line-height:1.15; margin:.45rem 0 1rem; }
        h2 { font-size:1.15rem; margin:0 0 .75rem; }
        .detail { display:grid; grid-template-columns:98px 1fr; gap:8px; padding:7px 0; border-bottom:1px solid #edf0f5; }
        .detail:last-child { border:0; }
        .label,.hint { color:var(--muted); }
        .notice { padding:13px 15px; border-radius:12px; margin:0 0 16px; background:#eff8f3; color:var(--ok); font-weight:650; }
        .notice.warn { background:#fff6ed; color:var(--warn); }
        .notice.error { background:#fff1f0; color:#b42318; }
        form { margin:0; }
        label { display:block; font-weight:650; margin:13px 0 6px; }
        input,select { width:100%; min-height:46px; border:1px solid #b9c2d0; border-radius:10px; padding:10px 12px; font:inherit; background:#fff; color:var(--ink); }
        input:focus,select:focus { outline:3px solid rgba(21,94,239,.18); border-color:var(--blue); }
        button { width:100%; min-height:48px; border:0; border-radius:11px; padding:11px 16px; margin-top:14px; font:700 1rem inherit; cursor:pointer; background:var(--blue); color:#fff; }
        button.secondary { background:#fff; color:var(--blue); border:1px solid var(--blue); }
        button.danger { background:#fff; color:#b54708; border:1px solid #f4b07a; }
        .check { display:flex; gap:10px; align-items:flex-start; font-weight:500; }
        .check input { width:20px; min-height:20px; margin:2px 0 0; flex:0 0 auto; }
        .small { font-size:.9rem; color:var(--muted); }
        [hidden] { display:none !important; }
        @media (max-width:420px) { main{margin:12px auto}.card{padding:19px;border-radius:16px}.detail{grid-template-columns:82px 1fr} }
    </style>
</head>
<body>
<main>
<?php
$valid = !empty($context['valid']) && empty($context['reason']);
$messages = [
    'confirmed' => ['Tu turno quedó confirmado.', 'ok'],
    'already_confirmed' => ['Este turno ya estaba confirmado.', 'ok'],
    'data_saved' => ['Los datos se guardaron correctamente.', 'ok'],
    'no_changes' => ['No había datos nuevos para guardar.', 'warn'],
    'rebooking_requested' => ['Recibimos tu solicitud. El turno no fue cancelado; Ana revisará la reprogramación.', 'ok'],
    'rebooking_already_requested' => ['La solicitud de reprogramación ya estaba registrada.', 'ok'],
    'validation_error' => [$error ?: 'Revisá los datos ingresados.', 'error'],
    'unavailable' => ['No pudimos completar la acción. El turno no fue modificado; probá nuevamente o escribinos por WhatsApp.', 'error'],
    'invalid_action' => ['La acción solicitada no es válida.', 'error'],
];
$weekdays = ['domingo','lunes','martes','miércoles','jueves','viernes','sábado'];
$months = [1=>'enero','febrero','marzo','abril','mayo','junio','julio','agosto','septiembre','octubre','noviembre','diciembre'];
?>
    <section class="card">
        <div class="brand">Consultorio de Ana Maldonado</div>
        <h1>Gestioná tu turno</h1>

        <?php if (!$valid): ?>
            <div class="notice error">Este enlace ya no es válido.</div>
            <p>Puede haber vencido o el turno pudo haber sido cancelado o reprogramado. Escribinos por WhatsApp para revisar el estado.</p>
        <?php else: ?>
            <?php if (isset($messages[$result])): [$text,$kind] = $messages[$result]; ?>
                <div class="notice <?= e($kind) ?>" role="status"><?= e($text) ?></div>
            <?php endif; ?>
            <?php $start = new DateTime($context['start_datetime']); ?>
            <div class="detail"><span class="label">Fecha</span><strong><?= e(ucfirst($weekdays[(int)$start->format('w')]) . ' ' . $start->format('j') . ' de ' . $months[(int)$start->format('n')]) ?></strong></div>
            <div class="detail"><span class="label">Hora</span><strong><?= e($start->format('H:i')) ?> hs</strong></div>
            <div class="detail"><span class="label">Atención</span><strong><?= e($context['service_name'] ?: 'Turno odontológico') ?></strong></div>
            <div class="detail"><span class="label">Estado</span><strong><?= !empty($context['confirmed']) ? 'Confirmado' : 'Pendiente de confirmación' ?></strong></div>
        <?php endif; ?>
    </section>

<?php if ($valid): ?>
    <section class="card">
        <h2>Confirmar asistencia</h2>
        <?php if (!empty($context['confirmed'])): ?>
            <div class="notice">Tu asistencia está confirmada.</div>
        <?php else: ?>
            <p class="hint">Confirmá que vas a asistir en la fecha y hora indicadas.</p>
            <form method="post" action="<?= e(site_url('turno/' . rawurlencode($token))) ?>">
                <input type="hidden" name="<?= e($csrf_name) ?>" value="<?= e($csrf_hash) ?>">
                <input type="hidden" name="action" value="confirm">
                <button type="submit">Confirmar asistencia</button>
            </form>
        <?php endif; ?>
    </section>

    <?php if (!empty($context['missing_fields'])): ?>
    <section class="card">
        <h2>Completar datos faltantes</h2>
        <p class="hint">Sólo mostramos los datos que todavía están vacíos. Los que ya fueron cargados no se pueden reemplazar desde este enlace.</p>
        <form method="post" action="<?= e(site_url('turno/' . rawurlencode($token))) ?>">
            <input type="hidden" name="<?= e($csrf_name) ?>" value="<?= e($csrf_hash) ?>">
            <input type="hidden" name="action" value="save_data">
            <?php if (in_array('dni', $context['missing_fields'], true)): ?>
                <label for="dni">DNI</label>
                <input id="dni" name="dni" inputmode="numeric" autocomplete="off" maxlength="12" placeholder="Sólo números">
            <?php endif; ?>
            <?php if (in_array('coverage', $context['missing_fields'], true)): ?>
                <label for="coverage">Obra social o atención particular</label>
                <select id="coverage" name="coverage">
                    <option value="">Seleccionar</option>
                    <?php foreach ($coverage_options as $option): ?>
                        <option value="<?= e($option) ?>"><?= e($option) ?></option>
                    <?php endforeach; ?>
                </select>
                <div id="other-wrap" hidden>
                    <label for="coverage-other">Nombre de la cobertura</label>
                    <input id="coverage-other" name="coverage_other" maxlength="80">
                </div>
            <?php endif; ?>
            <?php if (in_array('email', $context['missing_fields'], true)): ?>
                <label for="email">Correo electrónico <span class="small">(opcional)</span></label>
                <input id="email" name="email" type="email" autocomplete="email" maxlength="254">
            <?php endif; ?>
            <button type="submit" class="secondary">Guardar datos</button>
        </form>
    </section>
    <?php endif; ?>

    <section class="card">
        <h2>¿No podés asistir?</h2>
        <?php if (!empty($context['rebooking_requested'])): ?>
            <div class="notice">La solicitud de reprogramación ya fue registrada. Tu turno todavía no fue cancelado.</div>
        <?php else: ?>
            <p class="hint">Esto no cancela ni libera automáticamente el horario. Ana revisará tu solicitud.</p>
            <form method="post" action="<?= e(site_url('turno/' . rawurlencode($token))) ?>">
                <input type="hidden" name="<?= e($csrf_name) ?>" value="<?= e($csrf_hash) ?>">
                <input type="hidden" name="action" value="request_rebooking">
                <label class="check"><input type="checkbox" name="confirm_rebooking" value="1" required> Quiero solicitar que revisen otro día u horario.</label>
                <button type="submit" class="danger">Solicitar reprogramación</button>
            </form>
        <?php endif; ?>
    </section>
<?php endif; ?>
</main>
<script>
const coverage=document.getElementById('coverage');
const other=document.getElementById('other-wrap');
if(coverage&&other){const sync=()=>{other.hidden=coverage.value!=='Otra'};coverage.addEventListener('change',sync);sync();}
</script>
</body>
</html>
