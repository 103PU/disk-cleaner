/*
 * views/schedule.js -- ADC.views.schedule. Automated maintenance scheduling (SPEC 6.5).
 *
 * Configures and controls automated unattended disk cleaning via the Windows Task
 * Scheduler COM interface (Schedule.Service).
 *
 * Invariants:
 *   - Only SAFE-tier targets are allowed in unattended runs. The engine raises
 *     NonSafeTargetError if any caution or dangerous target is submitted, and the UI
 *     only ever offers targets from catalogue.schedulable.
 *   - The task runs headless (`--headless --preset=safe`), evaluates free disk space
 *     threshold if requested, writes a JSON audit report, and alerts via Windows toast.
 */
(function () {
  'use strict';

  var ADC = window.ADC = window.ADC || {};
  var views = ADC.views = ADC.views || {};
  var ui = ADC.ui;
  var i18n = ADC.i18n;
  var api = ADC.api;

  var DOW_KEYS = [
    { day: 1, i18n: 'schedule.dow.mon' },
    { day: 2, i18n: 'schedule.dow.tue' },
    { day: 3, i18n: 'schedule.dow.wed' },
    { day: 4, i18n: 'schedule.dow.thu' },
    { day: 5, i18n: 'schedule.dow.fri' },
    { day: 6, i18n: 'schedule.dow.sat' },
    { day: 0, i18n: 'schedule.dow.sun' }
  ];

  var host = null;
  var body = null;
  var statusLine = null;
  var active = false;

  var state = {
    loading: false,
    saving: false,
    guardSaving: false,
    guardRunning: false,
    status: null,
    guardStatus: null,
    guardLastEvent: null,
    volumes: [],
    schedIds: [],
    form: {
      enabled: false,
      frequency: 'daily',
      time_of_day: '09:00',
      days_of_week: [1],
      threshold_pct: 15,
      preset: 'safe',
      targets: [],
      notify: true
    },
    guardForm: {
      enabled: false,
      watch_volumes: ['C'],
      warn_free_gb: 5,
      critical_free_gb: 2,
      critical_free_pct: 5,
      check_interval_min: 15,
      cooldown_min: 30,
      clean_safe_targets: true,
      clean_agent_bloat: true,
      include_recycle_bin: true,
      notify: true,
      register_os_task: true
    },
    flash: null,
    flashTimer: null
  };

  /* --- helpers ------------------------------------------------------------------- */

  function setFlash(key, tone) {
    if (state.flashTimer) {
      window.clearTimeout(state.flashTimer);
      state.flashTimer = null;
    }
    state.flash = { key: key, tone: tone || 'success' };
    updateStatusLine();
    state.flashTimer = window.setTimeout(function () {
      state.flash = null;
      state.flashTimer = null;
      updateStatusLine();
    }, 4000);
  }

  function updateStatusLine() {
    if (!statusLine) { return; }
    ui.clear(statusLine);
    if (state.flash) {
      statusLine.className = state.flash.tone === 'warn'
        ? 'sched__status-msg sched__status-warn'
        : 'sched__status-msg';
      statusLine.appendChild(ui.el('span', { i18n: state.flash.key }));
      i18n.apply(statusLine);
    } else {
      statusLine.className = 'sched__status-msg';
    }
  }

  function syncFormFromStatus(st) {
    if (!st) { return; }
    state.form.enabled = st.enabled === true;
    state.form.frequency = st.frequency || 'daily';
    state.form.time_of_day = st.time_of_day || '09:00';
    state.form.days_of_week = (st.days_of_week && st.days_of_week.length) ? st.days_of_week.slice() : [1];
    state.form.threshold_pct = typeof st.threshold_pct === 'number' ? st.threshold_pct : 15;
    state.form.preset = 'safe';
    state.form.targets = (st.targets && st.targets.length) ? st.targets.slice() : [];
    state.form.notify = st.notify !== false;
  }

  function syncGuardFormFromStatus(gs) {
    if (!gs || !gs.config) { return; }
    var c = gs.config;
    state.guardForm.enabled = c.enabled === true;
    state.guardForm.watch_volumes = (c.watch_volumes && c.watch_volumes.length)
      ? c.watch_volumes.slice() : ['C'];
    state.guardForm.warn_free_gb = typeof c.warn_free_gb === 'number' ? c.warn_free_gb : 5;
    state.guardForm.critical_free_gb = typeof c.critical_free_gb === 'number' ? c.critical_free_gb : 2;
    state.guardForm.critical_free_pct = typeof c.critical_free_pct === 'number' ? c.critical_free_pct : 5;
    state.guardForm.check_interval_min = typeof c.check_interval_min === 'number' ? c.check_interval_min : 15;
    state.guardForm.cooldown_min = typeof c.cooldown_min === 'number' ? c.cooldown_min : 30;
    state.guardForm.clean_safe_targets = c.clean_safe_targets !== false;
    state.guardForm.clean_agent_bloat = c.clean_agent_bloat !== false;
    state.guardForm.include_recycle_bin = c.include_recycle_bin !== false;
    state.guardForm.notify = c.notify !== false;
    state.guardForm.register_os_task = c.register_os_task !== false;
  }

  /* --- API operations ------------------------------------------------------------ */

  function loadStatus() {
    state.loading = true;
    if (ADC.app && typeof ADC.app.catalog === 'function') {
      ADC.app.catalog().then(function (cat) {
        state.schedIds = (cat && cat.schedulable) ? cat.schedulable : [];
        if (active) { render(); }
      }, function () {});
    }
    if (ADC.app && typeof ADC.app.volumes === 'function') {
      ADC.app.volumes(true).then(function (res) {
        state.volumes = (res && res.volumes) || [];
        if (active) { render(); }
      }, function () {});
    }
    api.guardStatus().then(function (res) {
      state.guardStatus = res && res.status ? res.status : null;
      syncGuardFormFromStatus(state.guardStatus);
      if (active) { render(); }
    }, function () {});

    api.scheduleGet().then(function (res) {
      state.status = res && res.status ? res.status : null;
      syncFormFromStatus(state.status);
      state.loading = false;
      if (active) { render(); }
    }).catch(function (err) {
      state.loading = false;
      ui.showError(err);
      if (active) { render(); }
    });
  }

  function onSaveGuard() {
    if (state.guardSaving) { return; }
    state.guardSaving = true;
    render();

    var payload = {
      enabled: state.guardForm.enabled,
      watch_volumes: state.guardForm.watch_volumes,
      warn_free_gb: state.guardForm.warn_free_gb,
      critical_free_gb: state.guardForm.critical_free_gb,
      critical_free_pct: state.guardForm.critical_free_pct,
      check_interval_min: state.guardForm.check_interval_min,
      cooldown_min: state.guardForm.cooldown_min,
      clean_safe_targets: state.guardForm.clean_safe_targets,
      clean_agent_bloat: state.guardForm.clean_agent_bloat,
      include_recycle_bin: state.guardForm.include_recycle_bin,
      notify: state.guardForm.notify,
      register_os_task: state.guardForm.register_os_task
    };
    api.guardConfigSet(payload).then(function (res) {
      state.guardSaving = false;
      state.guardStatus = res && res.status ? res.status : null;
      syncGuardFormFromStatus(state.guardStatus);
      var taskErr = state.guardStatus && state.guardStatus.os_task && state.guardStatus.os_task.error;
      setFlash(taskErr ? 'guard.saved_task_warn' : 'guard.saved', taskErr ? 'warn' : 'success');
      if (active) { render(); }
    }).catch(function (err) {
      state.guardSaving = false;
      ui.showError(err);
      if (active) { render(); }
    });
  }

  function onGuardRun(mode) {
    if (state.guardRunning) { return; }
    if (mode === 'rescue') {
      ui.confirm({
        danger: false,
        i18n: 'guard.rescue.confirm_title',
        body: 'guard.rescue.confirm_body',
        confirmKey: 'action.confirm'
      }).then(function (ok) {
        if (ok) { executeGuardRun('rescue'); }
      });
      return;
    }
    executeGuardRun(mode);
  }

  function executeGuardRun(mode) {
    state.guardRunning = true;
    render();
    api.guardRunNow(mode).then(function (res) {
      state.guardRunning = false;
      state.guardLastEvent = res && res.event ? res.event : null;
      if (res && res.status) {
        state.guardStatus = res.status;
        syncGuardFormFromStatus(state.guardStatus);
      }
      if (state.guardLastEvent) {
        ui.toast(i18n.pickField(state.guardLastEvent, 'note') || '', {
          kind: mode === 'rescue' ? 'success' : 'info'
        });
      }
      if (active) { render(); }
    }).catch(function (err) {
      state.guardRunning = false;
      ui.showError(err);
      if (active) { render(); }
    });
  }

  function onSave() {
    if (state.saving) { return; }
    state.saving = true;
    render();

    var payload = {
      enabled: state.form.enabled,
      frequency: state.form.frequency,
      time_of_day: state.form.time_of_day,
      days_of_week: state.form.days_of_week,
      threshold_pct: state.form.threshold_pct,
      preset: 'safe',
      targets: state.form.targets,
      notify: state.form.notify
    };

    api.scheduleSet(payload).then(function (res) {
      state.saving = false;
      state.status = res && res.status ? res.status : null;
      syncFormFromStatus(state.status);
      setFlash(state.form.enabled ? 'schedule.saved' : 'schedule.disabled', 'success');
      if (active) { render(); }
    }).catch(function (err) {
      state.saving = false;
      setFlash('schedule.error', 'warn');
      ui.showError(err);
      if (active) { render(); }
    });
  }

  function onRunNow() {
    api.scheduleRunNow().then(function () {
      setFlash('schedule.triggered', 'info');
      loadStatus();
    }).catch(function (err) {
      ui.showError(err);
    });
  }

  function onDisable() {
    api.scheduleDelete().then(function (res) {
      state.status = res && res.status ? res.status : null;
      syncFormFromStatus(state.status);
      setFlash('schedule.disabled', 'info');
      if (active) { render(); }
    }).catch(function (err) {
      ui.showError(err);
    });
  }

  /* --- card builders ------------------------------------------------------------- */

  function buildGuardLiveCard() {
    var gs = state.guardStatus || {};
    var overall = gs.overall || 'ok';
    var overallTone = overall === 'critical' ? 'danger' : (overall === 'warning' ? 'warn' : 'success');
    var overallIcon = overall === 'critical' ? 'icon-dangerous' : (overall === 'warning' ? 'icon-caution' : 'icon-safe');
    var overallKey = overall === 'critical'
      ? 'guard.status.critical'
      : (overall === 'warning' ? 'guard.status.warning' : 'guard.status.ok');

    var wdRunning = gs.watchdog_running === true;
    var taskInstalled = gs.os_task && gs.os_task.installed === true;

    var badges = ui.el('div', { class: 'sched__guard-badges' }, [
      ui.tag({ tone: overallTone, icon: overallIcon, i18n: overallKey }),
      ui.tag({
        tone: wdRunning ? 'success' : 'info',
        icon: 'icon-shield',
        i18n: wdRunning ? 'guard.watchdog.on' : 'guard.watchdog.off'
      }),
      ui.tag({
        tone: taskInstalled ? 'success' : 'info',
        icon: 'icon-schedule',
        i18n: taskInstalled ? 'guard.task.installed' : 'guard.task.missing'
      })
    ]);

    var actions = ui.el('div', { class: 'sched__actions' }, [
      ui.btn({
        i18n: 'guard.btn.dry_run',
        icon: 'icon-search',
        variant: 'ghost',
        disabled: state.guardRunning,
        on: { click: function () { onGuardRun('dry_run'); } }
      }),
      ui.btn({
        i18n: 'guard.btn.rescue',
        icon: 'icon-clean',
        variant: 'primary',
        disabled: state.guardRunning,
        on: { click: function () { onGuardRun('rescue'); } }
      }),
      ui.btn({
        i18n: 'schedule.btn.refresh',
        icon: 'icon-refresh',
        variant: 'ghost',
        on: { click: loadStatus }
      })
    ]);

    var card = ui.card({
      i18n: 'guard.card.live',
      icon: 'icon-shield',
      class: 'sched__card'
    });

    card.body.appendChild(ui.el('div', { class: 'sched__status-row' }, [badges, actions]));

    var pressures = gs.pressures || [];
    if (pressures.length) {
      var volGrid = ui.el('div', { class: 'sched__guard-vols' });
      for (var i = 0; i < pressures.length; i += 1) {
        var p = pressures[i];
        var pTone = p.status === 'critical' ? 'danger' : (p.status === 'warning' ? 'warn' : 'success');
        var pKey = p.status === 'critical'
          ? 'guard.status.critical'
          : (p.status === 'warning' ? 'guard.status.warning' : 'guard.status.ok');
        var vChildren = [
          ui.el('div', { class: 'sched__guard-vol-head' }, [
            ui.el('span', { class: 'sched__info-val', text: p.display_name || (p.letter + ':') }),
            ui.tag({ tone: pTone, i18n: pKey })
          ]),
          ui.el('p', {
            class: 'sched__guard-vol-meta num',
            text: i18n.t('guard.vol.free_line', {
              free: i18n.fmtBytes(p.free_bytes),
              total: i18n.fmtBytes(p.total_bytes),
              pct: i18n.fmtPct(p.free_pct)
            })
          })
        ];
        if (p.shortfall_bytes > 0) {
          vChildren.push(ui.el('p', {
            class: 'sched__guard-vol-meta',
            text: i18n.t('guard.vol.shortfall', { size: i18n.fmtBytes(p.shortfall_bytes) })
          }));
        }
        volGrid.appendChild(ui.el('div', { class: 'sched__guard-vol' }, vChildren));
      }
      card.body.appendChild(volGrid);
    }

    if (gs.cooldown_remaining_s > 0) {
      card.body.appendChild(ui.el('p', {
        class: 'sched__guard-vol-meta',
        text: i18n.t('guard.cooldown_note', {
          min: i18n.fmtInt(Math.max(1, Math.ceil(gs.cooldown_remaining_s / 60)))
        })
      }));
    }

    if (gs.os_task && gs.os_task.error) {
      card.body.appendChild(ui.el('div', { class: 'sched__notice' }, [
        ui.icon('icon-caution', 'sched__notice-ico'),
        ui.el('p', {
          class: 'sched__notice-text',
          text: i18n.t('guard.task.error_notice', { error: String(gs.os_task.error) })
        })
      ]));
    }

    if (state.guardLastEvent) {
      card.body.appendChild(ui.el('div', { class: 'sched__guard-result' }, [
        ui.el('span', { class: 'sched__info-label', i18n: 'guard.last_result_label' }),
        ui.el('span', { class: 'sched__guard-hist-note', text: i18n.pickField(state.guardLastEvent, 'note') })
      ]));
    }

    var history = (gs.history || []).slice(0, 5);
    var histBox = ui.el('div', { class: 'sched__guard-history' }, [
      ui.el('span', { class: 'sched__info-label', i18n: 'guard.history.title' })
    ]);
    if (!history.length) {
      histBox.appendChild(ui.el('p', { class: 'sched__guard-vol-meta', i18n: 'guard.history.empty' }));
    } else {
      for (var h = 0; h < history.length; h += 1) {
        var ev = history[h];
        histBox.appendChild(ui.el('div', { class: 'sched__guard-hist-item' }, [
          ui.el('span', { class: 'sched__guard-hist-time mono', text: i18n.fmtDate(ev.ts) }),
          ui.el('span', { class: 'sched__guard-hist-note', text: i18n.pickField(ev, 'note') })
        ]));
      }
    }
    card.body.appendChild(histBox);
    return card;
  }

  function buildGuardConfigCard() {
    var card = ui.card({
      i18n: 'guard.card.config',
      icon: 'icon-settings',
      class: 'sched__card'
    });

    var fields = ui.el('div', { class: 'sched__fields' });

    var gEnable = ui.el('input', {
      type: 'checkbox',
      class: 'sched__check',
      checked: state.guardForm.enabled === true,
      on: { change: function (ev) { state.guardForm.enabled = ev.target.checked; } }
    });
    fields.appendChild(ui.field({
      i18n: 'guard.field.enabled',
      control: gEnable
    }));

    /* Watched volumes buttons */
    var availLetters = state.volumes.length
      ? state.volumes.map(function (v) { return v.letter; })
      : ['C'];
    var volBtns = ui.el('div', { class: 'sched__days' });
    for (var i = 0; i < availLetters.length; i += 1) {
      (function (ltr) {
        var isSel = state.guardForm.watch_volumes.indexOf(ltr) !== -1;
        volBtns.appendChild(ui.el('button', {
          type: 'button',
          class: isSel ? 'sched__day-btn is-active' : 'sched__day-btn',
          text: ltr + ':',
          on: {
            click: function () {
              var idx = state.guardForm.watch_volumes.indexOf(ltr);
              if (idx !== -1) {
                if (state.guardForm.watch_volumes.length > 1) {
                  state.guardForm.watch_volumes.splice(idx, 1);
                }
              } else {
                state.guardForm.watch_volumes.push(ltr);
              }
              render();
            }
          }
        }));
      })(availLetters[i]);
    }
    fields.appendChild(ui.field({
      i18n: 'guard.field.volumes',
      control: volBtns
    }));

    function numSelect(values, current, suffix, onPick) {
      var opts = [];
      var hasCur = false;
      for (var k = 0; k < values.length; k += 1) {
        if (values[k] === current) { hasCur = true; }
        opts.push(ui.el('option', {
          value: String(values[k]),
          text: String(values[k]) + suffix,
          attrs: values[k] === current ? { selected: 'selected' } : null
        }));
      }
      if (!hasCur) {
        opts.unshift(ui.el('option', {
          value: String(current),
          text: String(current) + suffix,
          attrs: { selected: 'selected' }
        }));
      }
      return ui.el('select', {
        class: 'sched__select',
        on: { change: function (ev) { onPick(Number(ev.target.value)); } }
      }, opts);
    }

    fields.appendChild(ui.field({
      i18n: 'guard.field.warn_gb',
      control: numSelect([3, 5, 10, 15, 20, 30], state.guardForm.warn_free_gb, ' GB', function (v) {
        state.guardForm.warn_free_gb = v || 5;
      })
    }));

    fields.appendChild(ui.field({
      i18n: 'guard.field.crit_gb',
      control: numSelect([1, 2, 3, 5, 8], state.guardForm.critical_free_gb, ' GB', function (v) {
        state.guardForm.critical_free_gb = v || 2;
      })
    }));

    fields.appendChild(ui.field({
      i18n: 'guard.field.crit_pct',
      control: numSelect([3, 5, 8, 10, 15], state.guardForm.critical_free_pct, '%', function (v) {
        state.guardForm.critical_free_pct = v || 5;
      })
    }));

    fields.appendChild(ui.field({
      i18n: 'guard.field.interval',
      control: numSelect([5, 10, 15, 30, 60], state.guardForm.check_interval_min, ' min', function (v) {
        state.guardForm.check_interval_min = v || 15;
      })
    }));

    fields.appendChild(ui.field({
      i18n: 'guard.field.cooldown',
      control: numSelect([15, 30, 60, 120], state.guardForm.cooldown_min, ' min', function (v) {
        state.guardForm.cooldown_min = v || 30;
      })
    }));

    function boolField(key, prop) {
      var box = ui.el('input', {
        type: 'checkbox',
        class: 'sched__check',
        checked: state.guardForm[prop] === true,
        on: { change: function (ev) { state.guardForm[prop] = ev.target.checked; } }
      });
      return ui.field({ i18n: key, control: box });
    }

    fields.appendChild(boolField('guard.field.safe_targets', 'clean_safe_targets'));
    fields.appendChild(boolField('guard.field.agent_bloat', 'clean_agent_bloat'));
    fields.appendChild(boolField('guard.field.recycle', 'include_recycle_bin'));
    fields.appendChild(boolField('guard.field.notify', 'notify'));
    fields.appendChild(boolField('guard.field.os_task', 'register_os_task'));

    card.body.appendChild(fields);
    card.body.appendChild(ui.el('div', { class: 'sched__actions' }, [
      ui.btn({
        i18n: 'guard.btn.save',
        icon: 'icon-shield',
        variant: 'primary',
        disabled: state.guardSaving,
        on: { click: onSaveGuard }
      })
    ]));
    return card;
  }

  function buildStatusCard() {
    var st = state.status || {};
    var isEnabled = st.enabled === true;
    var stateKey = isEnabled ? 'schedule.status.active' : 'schedule.status.disabled';
    var stateTone = isEnabled ? 'success' : 'info';
    if (st.state === 'running') {
      stateKey = 'schedule.status.running';
      stateTone = 'warn';
    } else if (!st.installed && isEnabled) {
      stateKey = 'schedule.status.not_configured';
      stateTone = 'warn';
    }

    var badge = ui.el('span', { class: 'tag tag--' + stateTone, i18n: stateKey });

    var nextRunVal = st.next_run_time || null;
    var lastRunVal = st.last_run_time || null;
    var lastResVal = null;
    if (st.last_result === 0) {
      lastResVal = 'schedule.success';
    } else if (typeof st.last_result === 'number') {
      lastResVal = String(st.last_result);
    }

    var grid = ui.el('div', { class: 'sched__info-grid' }, [
      ui.el('div', { class: 'sched__info-item' }, [
        ui.el('span', { class: 'sched__info-label', i18n: 'schedule.next_run' }),
        nextRunVal ? ui.el('span', { class: 'sched__info-val mono', text: nextRunVal })
                   : ui.el('span', { class: 'sched__info-val', i18n: 'schedule.never' })
      ]),
      ui.el('div', { class: 'sched__info-item' }, [
        ui.el('span', { class: 'sched__info-label', i18n: 'schedule.last_run' }),
        lastRunVal ? ui.el('span', { class: 'sched__info-val mono', text: lastRunVal })
                   : ui.el('span', { class: 'sched__info-val', i18n: 'schedule.never' })
      ]),
      ui.el('div', { class: 'sched__info-item' }, [
        ui.el('span', { class: 'sched__info-label', i18n: 'schedule.last_result' }),
        lastResVal ? (lastResVal === 'schedule.success' ? ui.el('span', { class: 'sched__info-val', i18n: lastResVal })
                                                       : ui.el('span', { class: 'sched__info-val mono', text: lastResVal }))
                   : ui.el('span', { class: 'sched__info-val', i18n: 'schedule.never' })
      ])
    ]);

    var actions = [
      ui.btn({
        i18n: 'schedule.btn.run_now',
        icon: 'icon-play',
        variant: 'ghost',
        on: { click: onRunNow }
      }),
      ui.btn({
        i18n: 'schedule.btn.refresh',
        icon: 'icon-refresh',
        variant: 'ghost',
        on: { click: loadStatus }
      })
    ];
    if (isEnabled) {
      actions.push(ui.btn({
        i18n: 'schedule.btn.disable',
        icon: 'icon-stop',
        variant: 'danger',
        on: { click: onDisable }
      }));
    }

    var card = ui.card({
      i18n: 'schedule.card.status',
      icon: 'icon-schedule',
      class: 'sched__card'
    });

    var row = ui.el('div', { class: 'sched__status-row' }, [badge, ui.el('div', { class: 'sched__actions' }, actions)]);
    card.body.appendChild(row);
    card.body.appendChild(grid);
    return card;
  }

  function buildConfigCard() {
    var card = ui.card({
      i18n: 'schedule.card.config',
      icon: 'icon-settings',
      class: 'sched__card'
    });

    var fields = ui.el('div', { class: 'sched__fields' });

    /* Enable checkbox */
    var enableBox = ui.el('input', {
      type: 'checkbox',
      class: 'sched__check',
      checked: state.form.enabled === true,
      on: {
        change: function (evt) {
          state.form.enabled = evt.target.checked;
        }
      }
    });
    fields.appendChild(ui.field({
      i18n: 'schedule.field.enabled',
      control: enableBox
    }));

    /* Frequency select */
    var freqSelect = ui.el('select', {
      class: 'sched__select',
      on: {
        change: function (evt) {
          state.form.frequency = evt.target.value;
          render();
        }
      }
    }, [
      ui.el('option', { value: 'daily', i18n: 'schedule.freq.daily', attrs: state.form.frequency === 'daily' ? { selected: 'selected' } : null }),
      ui.el('option', { value: 'weekly', i18n: 'schedule.freq.weekly', attrs: state.form.frequency === 'weekly' ? { selected: 'selected' } : null }),
      ui.el('option', { value: 'threshold', i18n: 'schedule.freq.threshold', attrs: state.form.frequency === 'threshold' ? { selected: 'selected' } : null })
    ]);
    fields.appendChild(ui.field({
      i18n: 'schedule.field.frequency',
      control: freqSelect
    }));

    /* Scheduled time */
    var timeInput = ui.el('input', {
      type: 'text',
      class: 'sched__time mono',
      attrs: { value: state.form.time_of_day, maxlength: '5', placeholder: '09:00' },
      on: {
        input: function (evt) {
          state.form.time_of_day = evt.target.value;
        }
      }
    });
    fields.appendChild(ui.field({
      i18n: 'schedule.field.time',
      control: timeInput
    }));

    /* Day of week buttons (for weekly) */
    if (state.form.frequency === 'weekly') {
      var daysWrap = ui.el('div', { class: 'sched__days' });
      for (var i = 0; i < DOW_KEYS.length; i += 1) {
        (function (item) {
          var isSel = state.form.days_of_week.indexOf(item.day) !== -1;
          var btn = ui.el('button', {
            type: 'button',
            class: isSel ? 'sched__day-btn is-active' : 'sched__day-btn',
            i18n: item.i18n,
            on: {
              click: function () {
                var idx = state.form.days_of_week.indexOf(item.day);
                if (idx !== -1) {
                  if (state.form.days_of_week.length > 1) {
                    state.form.days_of_week.splice(idx, 1);
                  }
                } else {
                  state.form.days_of_week.push(item.day);
                }
                render();
              }
            }
          });
          daysWrap.appendChild(btn);
        })(DOW_KEYS[i]);
      }
      fields.appendChild(ui.field({
        i18n: 'schedule.field.days',
        control: daysWrap
      }));
    }

    /* Threshold select */
    var threshSelect = ui.el('select', {
      class: 'sched__select',
      on: {
        change: function (evt) {
          state.form.threshold_pct = parseInt(evt.target.value, 10) || 15;
        }
      }
    }, [
      ui.el('option', { value: '10', i18n: 'schedule.threshold.10', attrs: state.form.threshold_pct === 10 ? { selected: 'selected' } : null }),
      ui.el('option', { value: '15', i18n: 'schedule.threshold.15', attrs: state.form.threshold_pct === 15 ? { selected: 'selected' } : null }),
      ui.el('option', { value: '20', i18n: 'schedule.threshold.20', attrs: state.form.threshold_pct === 20 ? { selected: 'selected' } : null })
    ]);
    fields.appendChild(ui.field({
      i18n: 'schedule.field.threshold',
      control: threshSelect
    }));

    /* Notification checkbox */
    var notifyBox = ui.el('input', {
      type: 'checkbox',
      class: 'sched__check',
      checked: state.form.notify === true,
      on: {
        change: function (evt) {
          state.form.notify = evt.target.checked;
        }
      }
    });
    fields.appendChild(ui.field({
      i18n: 'schedule.field.notify',
      control: notifyBox
    }));

    card.body.appendChild(fields);
    return card;
  }

  function buildTargetsCard() {
    var card = ui.card({
      i18n: 'schedule.card.targets',
      icon: 'icon-safe',
      class: 'sched__card'
    });

    /* Schedulable items summary */
    var schedIds = state.schedIds || [];
    var targetList = ui.el('div', { class: 'sched__targets' });

    /* Preset summary tile */
    var presetItem = ui.el('div', { class: 'sched__target-item' }, [
      ui.icon('icon-safe', 'risk__ico'),
      ui.el('span', { class: 'sched__target-name', i18n: 'schedule.targets.all_safe' }),
      ui.el('span', { class: 'tag tag--success', text: String(schedIds.length) })
    ]);
    targetList.appendChild(presetItem);

    card.body.appendChild(targetList);

    /* Save button */
    var saveBtn = ui.btn({
      i18n: 'schedule.btn.save',
      variant: 'primary',
      disabled: state.saving,
      on: { click: onSave }
    });
    var actionsWrap = ui.el('div', { class: 'sched__actions' }, [saveBtn]);
    card.body.appendChild(actionsWrap);

    return card;
  }

  /* --- main render --------------------------------------------------------------- */

  function render() {
    if (!body) { return; }
    ui.clear(body);

    body.appendChild(ui.el('div', { class: 'sched__col' }, [
      buildGuardLiveCard(),
      buildGuardConfigCard()
    ]));
    body.appendChild(ui.el('div', { class: 'sched__col' }, [
      buildStatusCard(),
      buildConfigCard(),
      buildTargetsCard()
    ]));

    i18n.apply(body);
    updateStatusLine();
  }

  /* --- lifecycle ----------------------------------------------------------------- */

  function mount(hostEl) {
    host = hostEl;
    statusLine = ui.el('div', { class: 'sched__status-msg' });
    body = ui.el('div', { class: 'sched__body' });
    host.appendChild(ui.el('div', { class: 'sched' }, [statusLine, body]));
  }

  function enter(hostEl, actions) {
    active = true;
    if (hostEl) { host = hostEl; }
    loadStatus();
    render();
    return actions;
  }

  function leave() {
    active = false;
    if (state.flashTimer) {
      window.clearTimeout(state.flashTimer);
      state.flashTimer = null;
    }
  }

  function relang() {
    render();
  }

  views.schedule = {
    mount: mount,
    enter: enter,
    leave: leave,
    relang: relang
  };
})();
