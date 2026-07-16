<?php extend('layouts/message_layout'); ?>

<?php section('content'); ?>

<div class="mb-4">
    <img src="<?= asset_url('assets/img/nolapenses-logo-azul.svg') ?>"
         alt="Nolapenses" class="mb-3" style="height: 72px; width: auto;">

    <h1 class="h3 text-primary fw-semibold mb-2">Calendarios Nolapenses</h1>
    <p class="text-muted mb-0">
        Elegí el calendario del profesional o negocio que querés gestionar.
    </p>
</div>

<div class="list-group text-start">
    <?php foreach (vars('calendars') as $calendar): ?>
        <a class="list-group-item list-group-item-action d-flex justify-content-between align-items-center py-3"
           href="<?= e($calendar['url']) ?>">
            <span>
                <strong class="d-block"><?= e($calendar['name']) ?></strong>
                <small class="text-muted"><?= e($calendar['description']) ?></small>
            </span>
            <i class="fas fa-arrow-right text-primary"></i>
        </a>
    <?php endforeach; ?>
</div>

<div class="small text-muted mt-4">
    Para agregar un nuevo cliente se crea un slug propio, por ejemplo
    <code>/nombrecliente</code>.
</div>

<?php end_section('content'); ?>
