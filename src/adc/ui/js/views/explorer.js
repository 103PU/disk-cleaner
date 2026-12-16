/*
 * views/explorer.js -- the Disk Explorer (docs/02-SPEC.md 6.2).
 *
 * "Chọn volume hoặc thư mục → quét có tiến độ, huỷ được. Bảng top-N thư mục và top-N
 * file theo size-on-disk, đào xuống từng cấp (breadcrumb), sort/filter. Treemap đơn
 * giản bằng SVG (không thư viện ngoài)."
 *
 * Four things worth knowing before reading the rest.
 *
 * 1. This view never sees a path it can send back. `explore_start` takes a volume
 *    letter or a `node_id` the engine minted, and every row arrives WITHOUT a `path`
 *    field (src/adc/engine/explorer.py, ExploreRow.as_dict). So drilling is safe by
 *    construction: the page can only ask for a folder it was already shown. The full
 *    path of the *current* folder does arrive, and is displayed -- paths may leave,
 *    they may not enter (SEC-02).
 *
 * 2. A level is a job, and it renders while it runs. `job_poll` carries
 *    `partial_results` for an explore job from the listing phase onward, so the folder
 *    list is on screen while the sizes are still arriving. Totals, map and table all
 *    repaint on each 250 ms snapshot; a repaint that happened to steal keyboard focus
 *    would make the table unusable mid-walk, which is why renderTable() remembers
 *    which control was focused and puts focus back.
 *
 * 3. The treemap is hand-rolled and lives in a fixed 1000x440 user-space viewBox with
 *    `width: 100%; height: auto`. Areas are proportions, and a uniform scale preserves
 *    proportions, so nothing here has to measure the DOM: no getBoundingClientRect, no
 *    ResizeObserver, no dependence on layout having settled. The algorithm is
 *    Bruls/Huizing/van Wijk squarified layout, ~30 lines below.
 *
 * 4. One walk at a time. The engine enforces it (`busy`), and this view asks
 *    `app().claimJob('explore')` BEFORE calling the bridge so two clicks cannot race.
 *    `leave()` stops polling but neither cancels the job nor drops the claim: a walk
 *    the user started keeps running while they look at another view, and `enter()`
 *    re-attaches to it instead of starting a second one.
 */
(function () {
  'use strict';

  var ADC = window.ADC = window.ADC || {};
  var views = ADC.views = ADC.views || {};
  var ui = ADC.ui;
  var i18n = ADC.i18n;
  var api = ADC.api;

  /* index.html loads the views before app.js, so ADC.app is resolved per call. */
  function app() { return ADC.app; }

  var DASH = '—';

  /* ui.js keeps SVG_NS to itself and ui.el() builds HTML elements, so this file needs
     its own namespace constant and its own tiny createElementNS helper. */
  var SVG_NS = 'http://www.w3.org/2000/svg';

  /* Treemap user space. 1000x440 is a hair wider than 2:1, which is the shape the
     content column gives it at every window width the app supports. */
  var MAP_W = 1000;
  var MAP_H = 440;
  /* Tiles are capped so a folder with 80 children does not turn into 80 slivers; the
     surplus is folded into the "everything else" tile rather than dropped, so the map
     always accounts for the whole folder. */
  var MAP_TILES = 36;
  /* A tile below this share of the total would be under a pixel wide at any realistic
     render size. Folding it in keeps the map free of invisible geometry. */
  var MAP_MIN_SHARE = 0.0008;
  var MAP_GAP = 2;

  /* A label needs room for itself and for the size under it, in user units. */
  var LABEL_MIN_W = 108;
  var LABEL_MIN_H = 44;
  /* Advance width of one character of --font-ui at the tile label size, measured in
     WebView2 148 and rounded up. Only used to decide where to cut a name, so an
     approximation is the right tool: being one character conservative is invisible,
     and measuring text would mean touching layout (see note 3 in the header). */
  var LABEL_CHAR = 8.4;

  /* --- small helpers ---------------------------------------------------------- */

  function nz(value) {
    return typeof value === 'number' && isFinite(value) ? value : 0;
  }

  function errText(err) {
    if (!err) { return ''; }
    if (typeof err.text === 'function') { return err.text(); }
    return String(err.message || err);
  }

  function svgEl(tag, attrs) {
    var node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (var key in attrs) {
        if (Object.prototype.hasOwnProperty.call(attrs, key)) {
          node.setAttribute(key, String(attrs[key]));
        }
      }
    }
    return node;
  }

  /* --- columns ---------------------------------------------------------------- */

  /*
   * The table's shape, once, because the header cells and the body cells have to agree
   * about order and alignment and there is no reason for that agreement to be implicit.
   *
   * `share` is not sortable: it is size divided by a constant, so sorting by it is
   * sorting by size and a second control for the same order would be a lie. `actions`
   * carries a real visible header rather than a hidden one, because this stylesheet has
   * no visually-hidden utility and inventing one for a single cell is not worth it.
   */
  var COLS = [
    { key: 'name', label: 'explorer.col.name', sortable: true, numeric: false },
    { key: 'size', label: 'explorer.col.size', sortable: true, numeric: true },
    { key: 'share', label: 'explorer.col.share', sortable: false, numeric: true },
    { key: 'items', label: 'explorer.col.items', sortable: true, numeric: true },
    { key: 'mtime', label: 'explorer.col.mtime', sortable: true, numeric: true },
    { key: 'actions', label: 'explorer.col.actions', sortable: false, numeric: false }
  ];

  var SORTS = {
    name: function (a, b) { return String(a.name).localeCompare(String(b.name)); },
    size: function (a, b) { return nz(a.size) - nz(b.size); },
    items: function (a, b) {
      return (nz(a.dirs) + nz(a.files)) - (nz(b.dirs) + nz(b.files));
    },
    mtime: function (a, b) { return nz(a.mtime) - nz(b.mtime); }
  };

  /* --- state ------------------------------------------------------------------ */

  var dom = null;

  /* The drive strip. `volsSeq` is a generation counter: a reply from a superseded
     request must not repaint over a newer one. */
  var vols = null;
  var volsError = null;
  var volsSeq = 0;

  /* `head` is the level's identity -- root, name, volume, node_id, parent_id, crumbs --
     and it arrives from explore_start's immediate reply, before the first poll, so the
     breadcrumb bar draws at once instead of after a 250 ms tick. `level` is the last
     partial_results payload: rows and totals, growing while the walk runs. */
  var head = null;
  var level = null;
  var levelSeq = 0;
  var outcome = null;

  var jobId = null;
  var watcher = null;
  var release = null;
  var running = false;
  var lastPct = 0;

  var sortKey = 'size';
  var sortAsc = false;
  var filterText = '';

  var activeTab = 'tree';
  var selectedVol = null;

  var largeState = {
    running: false,
    files: [],
    totalSize: 0,
    minMb: 100,
    cat: 'all',
    scannedVol: null
  };

  var dupesState = {
    running: false,
    groups: [],
    totalWasted: 0,
    totalFiles: 0,
    minKb: 1024,
    selectedIds: {},
    scannedVol: null
  };

  var culpritsSeq = 0;
  var culpritsState = {
    running: false,
    scannedVol: null,
    recentHours: 6,
    report: null,
    error: null
  };

  var agentsSeq = 0;
  var agentsAiSeq = 0;
  var advisorStatusSeq = 0;
  var agentsPending = false;
  var agentsSearchTimer = null;
  var agentsAiTickTimer = null;
  var agentsState = {
    running: false,
    cleaning: false,
    scanned: false,
    error: null,
    includeProjects: false,
    volFilter: 'all',
    recFilter: 'all',
    agentFilter: 'all',
    deleteMode: 'hard',
    searchText: '',
    items: [],
    totalBytes: 0,
    safeBytes: 0,
    reviewBytes: 0,
    activeCount: 0,
    byAgent: {},
    selectedIds: {},
    advisorLoaded: false,
    advisorBackend: '',
    advisorModel: '',
    advisorBackendModels: {},
    advisorMaxBatch: 12,
    advisorBackends: [],
    aiRunning: false,
    aiCancelling: false,
    aiAutoMode: false,
    aiAutoCleaning: false,
    aiAutoSummary: '',
    aiProgressDone: 0,
    aiProgressTotal: 0,
    aiStartedAt: 0,
    aiVerdicts: {},
    aiMeta: null
  };

  /* --- the walk --------------------------------------------------------------- */

  function openVolume(letter) {
    selectedVol = letter;
    if (activeTab === 'agents') {
      agentsState.volFilter = letter;
      renderVols();
      if (dom && dom.agentsVolSelect) {
        var hasOpt = false;
        var opts = dom.agentsVolSelect.querySelectorAll('option');
        for (var i = 0; i < opts.length; i += 1) {
          if (opts[i].value === letter) { hasOpt = true; break; }
        }
        if (!hasOpt) { rebuildAgentVolOptions(); }
        dom.agentsVolSelect.value = letter;
      }
      syncAgentsProjectToggle();
      scanAgents();
      return;
    }
    renderVols();
    if (activeTab === 'tree') {
      start(letter, null);
    } else if (activeTab === 'large') {
      scanLargeFiles(letter);
    } else if (activeTab === 'dupes') {
      scanDuplicates(letter);
    } else if (activeTab === 'culprits') {
      scanCulprits(letter);
    }
  }

  function openNode(nodeId) { if (nodeId) { start(null, nodeId); } }

  /*
   * Start a level. Exactly one of the two handles is passed -- the bridge refuses both
   * and refuses neither -- and neither of them is a path.
   *
   * The claim comes first, before the bridge call, because a user who double-clicks a
   * folder would otherwise get two walks racing for the same engine slot and a `busy`
   * error for the one that lost. Asking app() first turns that into a toast.
   */
  function start(volumeId, nodeId) {
    if (running) { return; }
    var claim = app().claimJob('explore');
    if (!claim) {
      var busy = app().busyWith();
      var known = busy === 'scan' || busy === 'clean' || busy === 'explore';
      ui.toast(i18n.t('explorer.busy', {
        kind: i18n.t('kind.' + (known ? busy : 'unknown'))
      }), { kind: 'warn' });
      return;
    }
    release = claim;

    var seq = ++levelSeq;
    outcome = null;
    level = null;
    lastPct = 0;
    setRunning(true);
    dom.progress.set(0, i18n.t('explorer.starting'));
    renderAll();

    api.exploreStart(volumeId, nodeId).then(function (started) {
      if (seq !== levelSeq) { return; }
      head = {
        root: started.root,
        name: started.name,
        volume: started.volume,
        node_id: started.node_id,
        parent_id: started.parent_id,
        crumbs: started.crumbs || []
      };
      selectedVol = started.volume;
      /* A new level is a new list; carrying the old filter over would hide rows the
         user never filtered. Sort order is a preference and does carry over. */
      filterText = '';
      if (dom.filter) { dom.filter.value = ''; }
      renderAll();
      attach(started.job_id);
    }, function (err) {
      if (seq !== levelSeq) { return; }
      finishRun();
      renderAll();
      ui.showError(err);
    });
  }

  function attach(id) {
    jobId = id;
    setRunning(true);
    watcher = api.watch(id, { onSnapshot: onSnapshot });
    watcher.promise.then(onSettled, onWatchFailed);
  }

  /*
   * One poll. `partial_results` for an explore job is the level itself -- the same
   * dict `ExploreRun.as_dict()` returns -- so a snapshot is all this view needs.
   *
   * The identity is taken from the snapshot when it disagrees with what is on screen,
   * which matters on re-attach: a walk started before the user wandered off to another
   * view comes back with its crumbs intact even though enter() knows only the job id.
   */
  function onSnapshot(snap) {
    if (!dom) { return; }
    lastPct = typeof snap.pct === 'number' ? snap.pct * 100 : 0;
    dom.progress.set(lastPct, snap.cancel_requested
      ? i18n.t('explorer.stopping')
      : i18n.pickField(snap, 'detail'));

    var partial = snap.partial_results;
    if (!partial || partial.kind !== 'explore') { return; }
    level = partial;
    if (!head || head.node_id !== partial.node_id) {
      head = {
        root: partial.root,
        name: partial.name,
        volume: partial.volume,
        node_id: partial.node_id,
        parent_id: partial.parent_id,
        crumbs: partial.crumbs || []
      };
    }
    renderAll();
  }

  /* Release the claim exactly once, on every exit path. Two releases would let a
     second walk start while the first is still winding down. */
  function finishRun() {
    if (release) {
      var done = release;
      release = null;
      done();
    }
    watcher = null;
    jobId = null;
    setRunning(false);
  }

  /*
   * The job ended. `cancelled` and `failed` are outcomes to render, not errors to
   * throw: a cancelled walk still measured something and those figures are worth
   * showing, flagged as partial.
   */
  function onSettled(snap) {
    finishRun();
    var final = snap || {};
    if (final.partial_results && final.partial_results.kind === 'explore') {
      level = final.partial_results;
    }
    outcome = final.state === 'cancelled' || final.state === 'failed' ? final.state : null;
    renderAll();
    if (outcome === 'cancelled') {
      ui.toast(i18n.t('explorer.cancelled'), { kind: 'info' });
    } else if (outcome === 'failed') {
      ui.toast(i18n.t('explorer.failed'), { kind: 'error' });
    }
  }

  /*
   * Polling itself became impossible. `no_such_job` is the ordinary case and not
   * really a failure: the engine forgot a finished job while this view was on another
   * screen, so there is nothing to recover and nothing to alarm anyone about.
   */
  function onWatchFailed(err) {
    finishRun();
    renderAll();
    if (err && err.code === 'no_such_job') {
      ui.toast(i18n.t('explorer.lost'), { kind: 'info' });
      return;
    }
    ui.showError(err);
  }

  function stopWalk() {
    if (!watcher) { return; }
    /* Disable the button, not the walk: the engine checks its cancel flag between
       entries, so the job settles on its own and finishRun() does the rest. */
    dom.stop.disabled = true;
    dom.progress.set(lastPct, i18n.t('explorer.stopping'));
    watcher.cancel();
  }

  function setRunning(on) {
    running = on;
    if (!dom) { return; }
    dom.stop.hidden = !on;
    dom.stop.disabled = false;
    dom.progress.hidden = !on;
  }

  function reveal(nodeId) {
    if (!nodeId) { return; }
    /* The only method that answers with a path. It opens the folder the id names --
       and for a file's id, its parent, because os.startfile on a file would run it. */
    api.exploreReveal(nodeId).then(function (res) {
      ui.toast(i18n.t('explorer.revealed', { path: (res && res.opened) || '' }), {
        kind: 'success'
      });
    }, function (err) { ui.showError(err); });
  }

  /* --- drives ----------------------------------------------------------------- */

  function loadVolumes(force) {
    var seq = ++volsSeq;
    volsError = null;
    app().volumes(force).then(function (payload) {
      if (seq !== volsSeq) { return; }
      vols = (payload && payload.volumes) || [];
      renderVols();
      rebuildAgentVolOptions();
    }, function (err) {
      if (seq !== volsSeq) { return; }
      vols = null;
      volsError = err;
      renderVols();
    });
  }

  function retryBtn(fn) {
    return ui.btn({ i18n: 'explorer.retry', variant: 'ghost', size: 'sm', on: { click: fn } });
  }

  function volButton(vol) {
    var letter = vol.letter;
    var node = ui.el('button', {
      class: 'dx__vol',
      type: 'button',
      disabled: running || largeState.running || dupesState.running,
      on: { click: function () { openVolume(letter); } }
    }, [
      ui.icon('icon-disk', 'dx__vol-ico'),
      ui.el('span', { class: 'dx__vol-body' }, [
        ui.el('span', {
          class: 'dx__vol-name',
          text: vol.display_name || vol.root || String(letter || '')
        }),
        ui.el('span', {
          class: 'dx__vol-meta num',
          text: i18n.t('explorer.vol.free', {
            free: i18n.fmtBytes(vol.free),
            total: i18n.fmtBytes(vol.total)
          })
        })
      ])
    ]);
    /* The drive whose tree is on screen. aria-current says it out loud, because a
       tinted border is not information. */
    var activeLetter = activeTab === 'agents'
      ? (agentsState.volFilter !== 'all' ? agentsState.volFilter : null)
      : ((head && head.volume) || selectedVol || (vols && vols[0] && vols[0].letter));
    if (activeLetter && activeLetter === letter) {
      node.classList.add('is-active');
      node.setAttribute('aria-current', 'true');
    }
    return node;
  }

  /*
   * Three states, and they are not the same thing: a failed call gets an error and a
   * retry, a call still in flight gets nothing (the panel is one paint away), and an
   * empty list gets told so.
   */
  function renderVols() {
    if (!dom) { return; }
    ui.clear(dom.vols);
    if (volsError) {
      dom.vols.appendChild(ui.emptyState({
        icon: 'icon-caution',
        i18n: 'explorer.vol.error',
        text: errText(volsError),
        action: retryBtn(function () { loadVolumes(true); })
      }));
      return;
    }
    if (vols === null) { return; }
    if (!vols.length) {
      dom.vols.appendChild(ui.emptyState({ icon: 'icon-disk', i18n: 'explorer.vol.none' }));
      return;
    }
    for (var i = 0; i < vols.length; i += 1) { dom.vols.appendChild(volButton(vols[i])); }
  }

  /* --- breadcrumbs ------------------------------------------------------------ */

  /*
   * Every crumb is a fresh handle the engine minted for this level, so climbing back
   * up is the same call as drilling down and the page still never names a path.
   *
   * `parent_id === null` is how the engine says "this is a volume root", which is what
   * disables Up -- the alternative would be parsing a path this view was never given.
   */
  function crumbButton(crumb, here) {
    var nodeId = crumb.node_id;
    var node = ui.el('button', {
      class: here ? 'dx__crumb dx__crumb--here' : 'dx__crumb',
      type: 'button',
      disabled: running || here,
      text: crumb.label,
      on: { click: function () { openNode(nodeId); } }
    });
    if (here) { node.setAttribute('aria-current', 'page'); }
    return node;
  }

  function renderCrumbs() {
    if (!dom) { return; }
    ui.clear(dom.crumbs);
    if (!head) { return; }
    var upId = head.parent_id;
    dom.crumbs.appendChild(ui.btn({
      icon: 'icon-chevron',
      label: 'explorer.up',
      variant: 'ghost',
      size: 'sm',
      class: 'dx__up',
      disabled: running || !upId,
      on: { click: function () { openNode(upId); } }
    }));
    var crumbs = head.crumbs || [];
    for (var i = 0; i < crumbs.length; i += 1) {
      if (i > 0) { dom.crumbs.appendChild(ui.icon('icon-chevron', 'dx__crumb-sep')); }
      dom.crumbs.appendChild(crumbButton(crumbs[i], i === crumbs.length - 1));
    }
  }

  function renderPath() {
    if (!dom) { return; }
    dom.path.textContent = head ? String(head.root || '') : '';
    dom.path.hidden = !head;
    dom.reload.disabled = running || !head;
    dom.revealHere.disabled = !head;
  }

  /* --- totals ----------------------------------------------------------------- */

  /*
   * `truncated` on the totals means the level hit its time budget, so every figure
   * derived from it is a lower bound. fmtBytes({truncated: true}) is what puts the
   * "≥" in front, and the same flag drives the note under the table.
   */
  function renderTotals() {
    if (!dom) { return; }
    ui.clear(dom.totals);
    var t = level && level.totals;
    if (!t) { return; }
    var lower = t.truncated === true;
    ui.append(dom.totals, [
      ui.stat({
        value: i18n.fmtBytes(t.total_size, { truncated: lower }),
        i18n: 'explorer.total',
        tone: lower ? 'warn' : null,
        hint: lower ? i18n.t('explorer.total.partial') : null
      }),
      ui.stat({ value: i18n.fmtInt(t.children), i18n: 'explorer.children' }),
      ui.stat({ value: i18n.fmtInt(t.dirs), i18n: 'explorer.dirs' }),
      ui.stat({ value: i18n.fmtInt(t.files), i18n: 'explorer.files' }),
      ui.stat({
        value: i18n.fmtDuration(t.elapsed_s),
        i18n: 'explorer.elapsed',
        hint: nz(t.to_measure) > 0 ? i18n.t('explorer.measured', {
          done: i18n.fmtInt(t.measured),
          all: i18n.fmtInt(t.to_measure)
        }) : null
      })
    ]);
  }

  /* --- treemap ---------------------------------------------------------------- */

  /*
   * What goes on the map, and the one invariant it keeps: the tiles account for the
   * whole folder. Rows past the cap and rows too small to draw are not dropped, they
   * are added to the remainder tile -- which starts from `other_size`, the engine's own
   * "measured but not shown" figure, so the map cannot quietly disagree with the total.
   */
  /* The tile vocabulary is closed: four classes, four rules, nothing built from an
     engine string that might one day gain a fifth member. */
  function tileKind(kind) {
    if (kind === 'dir') { return 'dir'; }
    if (kind === 'link') { return 'link'; }
    return 'file';
  }

  function mapItems() {
    var t = (level && level.totals) || {};
    var rows = (level && level.rows) || [];
    var total = nz(t.total_size);
    var out = [];
    var covered = 0;
    for (var i = 0; i < rows.length && out.length < MAP_TILES; i += 1) {
      var value = nz(rows[i].size);
      if (value <= 0) { continue; }
      if (total > 0 && value / total < MAP_MIN_SHARE) { continue; }
      out.push({
        row: rows[i],
        name: String(rows[i].name),
        kind: tileKind(rows[i].kind),
        value: value
      });
      covered += value;
    }
    if (!out.length) { return out; }
    var rest = Math.max(0, total - covered);
    if (total > 0 && rest / total >= MAP_MIN_SHARE) {
      out.push({ row: null, name: i18n.t('explorer.map.other'), kind: 'other', value: rest });
    }
    return out;
  }

  /*
   * The worst aspect ratio a row of tiles would have if it were laid along `side` with
   * total area `sum`. One tile of area `a` in a strip of thickness `sum / side` is
   * `(sum / side)` by `(a * side / sum)`, so its aspect is
   *
   *     max( sum² / (a · side²) ,  a · side² / sum² )
   *
   * and the worst tile in the row is the smallest or the largest one -- hence only
   * those two need testing. This is Bruls/Huizing/van Wijk, "Squarified Treemaps".
   */
  function worst(sum, side, minValue, maxValue) {
    var s2 = sum * sum;
    var side2 = side * side;
    return Math.max(s2 / (minValue * side2), (maxValue * side2) / s2);
  }

  /*
   * Lay `items` (each with an `area`, biggest first) into the rectangle x/y/w/h.
   *
   * Rows grow while adding the next tile makes the worst aspect ratio better, and are
   * flushed the moment it makes it worse; the strip always runs along the shorter side,
   * which is what keeps tiles near-square instead of degenerating into ribbons.
   */
  function squarify(items, x, y, w, h) {
    var placed = [];
    var start = 0;
    while (start < items.length && w > 0.5 && h > 0.5) {
      var side = Math.min(w, h);
      var sum = items[start].area;
      var best = worst(sum, side, items[start].area, items[start].area);
      var end = start + 1;
      while (end < items.length) {
        var grown = sum + items[end].area;
        /* items are sorted descending, so the row's min is the newcomer and its max is
           the tile that opened the row. */
        var candidate = worst(grown, side, items[end].area, items[start].area);
        if (candidate > best) { break; }
        best = candidate;
        sum = grown;
        end += 1;
      }
      var thick = sum / side;
      var along = 0;
      for (var i = start; i < end; i += 1) {
        var span = items[i].area / thick;
        if (w >= h) {
          placed.push({ item: items[i], x: x, y: y + along, w: thick, h: span });
        } else {
          placed.push({ item: items[i], x: x + along, y: y, w: span, h: thick });
        }
        along += span;
      }
      if (w >= h) { x += thick; w -= thick; } else { y += thick; h -= thick; }
      start = end;
    }
    return placed;
  }

  function layoutMap(items) {
    var total = 0;
    var i;
    for (i = 0; i < items.length; i += 1) { total += items[i].value; }
    if (total <= 0) { return []; }
    /* Areas, not sizes: scaled so the tiles fill the viewBox exactly. Everything after
       this point is geometry in user units and knows nothing about bytes. */
    var scale = (MAP_W * MAP_H) / total;
    for (i = 0; i < items.length; i += 1) { items[i].area = items[i].value * scale; }
    /* Rows arrive biggest-first, but the remainder tile is appended last and can be
       larger than the tail, and squarify() requires descending order. */
    items.sort(function (a, b) { return b.area - a.area; });
    return squarify(items, 0, 0, MAP_W, MAP_H);
  }

  /* Cut a name to what fits, rather than letting SVG text run over its neighbour --
     SVG has no overflow clipping to fall back on. */
  function clip(text, width) {
    var room = Math.floor((width - 12) / LABEL_CHAR);
    if (room < 4) { return ''; }
    var name = String(text);
    return name.length <= room ? name : name.slice(0, room - 1) + '…';
  }

  function tile(box, total) {
    var item = box.item;
    var drillable = item.row && item.row.kind === 'dir';
    var classes = ['dx__tile', 'dx__tile--' + item.kind];
    if (drillable) { classes.push('dx__tile--open'); }
    var group = svgEl('g', { class: classes.join(' ') });

    var share = total > 0 ? (item.value / total) * 100 : 0;
    /* A native SVG tooltip. The map is one aria leaf (see renderMap), so this is a
       pointer affordance only -- the table below carries the same figures for keyboard
       and screen-reader users. */
    var tip = svgEl('title');
    tip.textContent = i18n.t('explorer.map.tip', {
      name: item.name,
      size: i18n.fmtBytes(item.value),
      pct: i18n.fmtPct(share)
    });
    group.appendChild(tip);

    var x = box.x + MAP_GAP;
    var y = box.y + MAP_GAP;
    var w = Math.max(0, box.w - MAP_GAP);
    var h = Math.max(0, box.h - MAP_GAP);
    group.appendChild(svgEl('rect', {
      class: 'dx__tile-box', x: x, y: y, width: w, height: h, rx: 3
    }));

    if (w >= LABEL_MIN_W && h >= LABEL_MIN_H) {
      var label = clip(item.name, w);
      if (label) {
        var name = svgEl('text', { class: 'dx__tile-name', x: x + 6, y: y + 20 });
        name.textContent = label;
        group.appendChild(name);
        var size = svgEl('text', { class: 'dx__tile-size', x: x + 6, y: y + 37 });
        size.textContent = i18n.fmtBytes(item.value, { truncated: item.row
          ? item.row.truncated === true : false });
        group.appendChild(size);
      }
    }

    if (drillable) {
      var nodeId = item.row.node_id;
      group.addEventListener('click', function () {
        if (!running) { openNode(nodeId); }
      });
    }
    return group;
  }

  /*
   * The map, as one image.
   *
   * `role="img"` with a label is deliberate: it makes the whole SVG a single leaf for
   * assistive technology instead of 37 unlabelled shapes, and the table underneath is
   * the accessible equivalent -- same rows, same figures, real buttons, reachable by
   * keyboard. Nothing here is the only way to do anything.
   */
  function renderMap() {
    if (!dom) { return; }
    ui.clear(dom.map);
    if (!level) { return; }
    var items = mapItems();
    if (!items.length) {
      dom.map.appendChild(ui.el('p', { class: 'dx__map-empty', i18n: 'explorer.map.empty' }));
      return;
    }
    var boxes = layoutMap(items);
    var t = level.totals || {};
    var total = nz(t.total_size);
    var canvas = svgEl('svg', {
      class: 'dx__map-svg',
      viewBox: '0 0 ' + MAP_W + ' ' + MAP_H,
      /* Areas survive a non-uniform scale -- both axes multiply into every tile, so
         every tile changes by the same factor and the proportions hold. Only the
         squareness would suffer, and only if something ever forced a box that is not
         1000:440, which `height: auto` does not. */
      preserveAspectRatio: 'none',
      role: 'img'
    });
    canvas.setAttribute('aria-label', i18n.t('explorer.map.label', {
      count: i18n.fmtInt(boxes.length),
      size: i18n.fmtBytes(total, { truncated: t.truncated === true })
    }));
    for (var i = 0; i < boxes.length; i += 1) {
      canvas.appendChild(tile(boxes[i], total));
    }
    dom.map.appendChild(canvas);
  }

  /* --- table ------------------------------------------------------------------ */

  function visibleRows() {
    var rows = (level && level.rows) || [];
    var needle = filterText.trim().toLowerCase();
    var out = [];
    for (var i = 0; i < rows.length; i += 1) {
      if (!needle || String(rows[i].name).toLowerCase().indexOf(needle) !== -1) {
        out.push(rows[i]);
      }
    }
    var cmp = SORTS[sortKey] || SORTS.size;
    out.sort(function (a, b) {
      var delta = cmp(a, b);
      return sortAsc ? delta : -delta;
    });
    return out;
  }

  function sortBy(key, numeric) {
    if (sortKey === key) {
      sortAsc = !sortAsc;
    } else {
      sortKey = key;
      /* Names read best A→Z, numbers best biggest-first. */
      sortAsc = !numeric;
    }
    renderTable();
  }

  /*
   * A sortable column header: a real <button> inside the <th>, with `aria-sort` on the
   * th itself. The button is what makes the sort reachable by keyboard; aria-sort is
   * what tells a screen reader the table is ordered and which way.
   */
  function headCell(col) {
    var active = col.sortable && sortKey === col.key;
    var classes = ['dx__th'];
    if (col.numeric) { classes.push('dx__th--num'); }
    if (active) { classes.push('dx__th--sorted'); }
    var cell = ui.el('th', { class: classes.join(' '), attrs: { scope: 'col' } });
    if (!col.sortable) {
      cell.appendChild(ui.el('span', { i18n: col.label }));
      return cell;
    }
    cell.setAttribute('aria-sort', active ? (sortAsc ? 'ascending' : 'descending') : 'none');
    var button = ui.el('button', {
      class: 'dx__sort',
      type: 'button',
      attrs: {
        'data-dx': 'h-' + col.key,
        'aria-label': i18n.t('explorer.sort', { col: i18n.t(col.label) })
      },
      on: { click: function () { sortBy(col.key, col.numeric); } }
    }, [ui.el('span', { i18n: col.label })]);
    /* Two calls rather than one with a computed class, so the stylesheet audit can see
       both arrows and prove both have a rule. */
    if (active && sortAsc) { button.appendChild(ui.icon('icon-chevron', 'dx__arrow dx__arrow--up')); }
    if (active && !sortAsc) { button.appendChild(ui.icon('icon-chevron', 'dx__arrow dx__arrow--down')); }
    cell.appendChild(button);
    return cell;
  }

  /* No file glyph was added to the sprite: icon-log is already a document, and a second
     near-identical symbol would be weight for nothing. icon-link is new -- a reparse
     point is a thing this UI had no way to draw before. */
  function kindIcon(row) {
    if (row.kind === 'dir') { return ui.icon('icon-folder', 'dx__row-ico'); }
    if (row.kind === 'link') { return ui.icon('icon-link', 'dx__row-ico'); }
    return ui.icon('icon-log', 'dx__row-ico');
  }

  function itemsText(row) {
    if (row.kind !== 'dir') { return DASH; }
    return i18n.t('explorer.items', {
      dirs: i18n.fmtInt(nz(row.dirs)),
      files: i18n.fmtInt(nz(row.files))
    });
  }

  /*
   * Why a row's number might not be what it looks like. Every one of these is a fact
   * the engine sent, and every one of them changes how the size should be read -- a
   * junction is not sized at all, a divergent folder is compressed or sparse, a denied
   * subtree is missing from the sum.
   */
  function rowTags(row) {
    var tags = [];
    if (row.kind === 'link') {
      tags.push(ui.tag({
        tone: 'info', icon: 'icon-link',
        i18n: 'explorer.tag.link', title: 'explorer.tag.link.help'
      }));
    }
    if (row.divergent === true) {
      tags.push(ui.tag({
        tone: 'info',
        i18n: 'explorer.tag.divergent', title: 'explorer.tag.divergent.help'
      }));
    }
    if (nz(row.denied_count) > 0) {
      tags.push(ui.tag({
        tone: 'warn', icon: 'icon-lock',
        text: i18n.t('explorer.tag.denied', { n: i18n.fmtInt(row.denied_count) })
      }));
    }
    if (row.error) {
      /* The engine's own wording, already localised, rather than a code this view
         would have to keep a table for. */
      tags.push(ui.tag({ tone: 'danger', icon: 'icon-caution', text: String(row.error) }));
    }
    if (!tags.length) { return null; }
    return ui.el('span', { class: 'dx__row-tags' }, tags);
  }

  /*
   * Drill is offered for folders only. A file's handle is refused by `explore_start`
   * with `bad_input`, and a link's is deliberately not followed: a junction can point
   * at its own ancestor and walking one is how you measure a directory tree forever.
   * Reveal is offered for everything and stays enabled during a walk -- it opens a
   * window, it does not touch the job.
   */
  function rowActions(row) {
    var out = [];
    var nodeId = row.node_id;
    if (row.kind === 'dir') {
      var drill = ui.btn({
        icon: 'icon-chevron',
        label: 'explorer.row.open',
        variant: 'bare',
        size: 'sm',
        disabled: running,
        on: { click: function () { openNode(nodeId); } }
      });
      drill.setAttribute('data-dx', 'o-' + nodeId);
      out.push(drill);
    }
    var open = ui.btn({
      icon: 'icon-explorer',
      label: 'explorer.row.reveal',
      variant: 'bare',
      size: 'sm',
      on: { click: function () { reveal(nodeId); } }
    });
    open.setAttribute('data-dx', 'r-' + nodeId);
    out.push(open);
    return out;
  }

  function rowNode(row, total) {
    var share = total > 0 ? (nz(row.size) / total) * 100 : 0;
    return ui.el('tr', { class: 'dx__tr' }, [
      ui.el('td', { class: 'dx__td dx__td--name' }, [
        kindIcon(row),
        ui.el('span', { class: 'dx__name', text: String(row.name) }),
        rowTags(row)
      ]),
      /* ui.size() takes the row, not the number, so `truncated` keeps its "≥" and its
         explanatory tooltip instead of being flattened into a plain figure. */
      ui.el('td', { class: 'dx__td num' }, [ui.size(row)]),
      ui.el('td', { class: 'dx__td num', text: total > 0 ? i18n.fmtPct(share) : DASH }),
      ui.el('td', { class: 'dx__td num', text: itemsText(row) }),
      ui.el('td', { class: 'dx__td num', text: row.mtime ? i18n.fmtDate(row.mtime) : DASH }),
      ui.el('td', { class: 'dx__td dx__td--act' }, rowActions(row))
    ]);
  }

  /*
   * Focus survives a repaint.
   *
   * The table is rebuilt on every 250 ms snapshot while a walk runs. Rebuilding the
   * subtree that holds the focused element moves focus to <body>, which for a keyboard
   * user means the table cannot be used at all until the walk ends. So the focused
   * control is identified by a stable key -- the column, or the node id plus which of
   * its two buttons -- and focus is put back on the equivalent control afterwards.
   *
   * The key is checked against a pattern before it reaches querySelector because it is
   * built from engine data; node ids are hex, but "it cannot contain a quote" is a
   * property worth asserting rather than assuming.
   */
  var FOCUS_KEY = /^[a-z]-[a-z0-9_]+$/;

  function focusKey() {
    var active = document.activeElement;
    if (!active || !dom.tableWrap.contains(active)) { return null; }
    var key = active.getAttribute('data-dx');
    return key && FOCUS_KEY.test(key) ? key : null;
  }

  function restoreFocus(key) {
    if (!key) { return; }
    var target = dom.tableWrap.querySelector('[data-dx="' + key + '"]');
    if (target && !target.disabled) { target.focus(); }
  }

  function renderTable() {
    if (!dom) { return; }
    var keep = focusKey();
    var rows = visibleRows();
    var all = ((level && level.rows) || []).length;
    var total = nz(level && level.totals && level.totals.total_size);

    ui.clear(dom.thead);
    var headRow = ui.el('tr', null, null);
    for (var c = 0; c < COLS.length; c += 1) { headRow.appendChild(headCell(COLS[c])); }
    dom.thead.appendChild(headRow);

    ui.clear(dom.tbody);
    for (var i = 0; i < rows.length; i += 1) {
      dom.tbody.appendChild(rowNode(rows[i], total));
    }

    dom.count.textContent = all
      ? i18n.t('explorer.showing', {
        shown: i18n.fmtInt(rows.length),
        all: i18n.fmtInt(all)
      })
      : '';
    dom.tableWrap.hidden = !rows.length;
    ui.clear(dom.tableEmpty);
    if (!rows.length && level) {
      dom.tableEmpty.appendChild(ui.emptyState({
        icon: 'icon-folder',
        i18n: all ? 'explorer.rows.filtered' : 'explorer.rows.none'
      }));
    }
    restoreFocus(keep);
  }

  /* --- notes ------------------------------------------------------------------- */

  function noteRow(name, child) {
    return ui.el('p', { class: 'dx__note' }, [ui.icon(name, 'dx__note-ico'), child]);
  }

  function note(name, key) {
    return noteRow(name, ui.el('span', { i18n: key }));
  }

  function noteText(name, text) {
    return noteRow(name, ui.el('span', { text: text }));
  }

  /*
   * Everything that qualifies the numbers above, stated in words under them.
   *
   * A level that ran out of budget, a denied subtree, a run measuring logical size
   * instead of size on disk: each of these makes the total mean something slightly
   * different, and none of them is visible from the figure itself.
   */
  function renderNotes() {
    if (!dom) { return; }
    ui.clear(dom.notes);
    var t = level && level.totals;
    if (!t) { return; }
    var out = [];
    if (t.truncated === true) { out.push(note('icon-caution', 'explorer.note.truncated')); }
    if (t.measured_on_disk === false) { out.push(note('icon-info', 'explorer.note.logical')); }
    if (nz(t.omitted) > 0) {
      out.push(noteText('icon-info', i18n.t('explorer.note.omitted', {
        n: i18n.fmtInt(t.omitted)
      })));
    }
    if (nz(t.denied_count) > 0) {
      out.push(noteText('icon-lock', i18n.t('explorer.note.denied', {
        n: i18n.fmtInt(t.denied_count)
      })));
    }
    if (t.error) { out.push(noteText('icon-dangerous', String(t.error))); }
    if (outcome === 'cancelled') { out.push(note('icon-stop', 'explorer.note.cancelled')); }
    ui.append(dom.notes, out);
  }

  function renderAll() {
    if (!dom) { return; }
    renderVols();
    if (activeTab === 'tree') {
      renderCrumbs();
      renderPath();
      renderTotals();
      renderMap();
      renderTable();
      renderNotes();
      dom.body.hidden = !head;
      dom.empty.hidden = !!head;
      var hasWalk = !!(head && head.node_id);
      dom.reload.disabled = running || !hasWalk;
      dom.revealHere.disabled = !hasWalk;
    } else if (activeTab === 'large') {
      renderLargeFiles();
    } else if (activeTab === 'dupes') {
      renderDuplicates();
    } else if (activeTab === 'agents') {
      renderAgents();
    } else if (activeTab === 'culprits') {
      renderCulprits();
    }
  }

  /* --- Large Files Hunter (Phase 2) ------------------------------------------- */

  function currentVolume() {
    if (selectedVol) { return selectedVol; }
    if (head && head.volume) { return head.volume; }
    if (vols && vols.length) { return vols[0].letter; }
    return 'C';
  }

  function categoryLabel(cat) {
    if (cat === 'media') { return i18n.t('explorer.large.cat_media'); }
    if (cat === 'archive') { return i18n.t('explorer.large.cat_archive'); }
    if (cat === 'installer') { return i18n.t('explorer.large.cat_installer'); }
    if (cat === 'document') { return i18n.t('explorer.large.cat_document'); }
    return i18n.t('explorer.large.cat_other');
  }

  function scanLargeFiles(vol) {
    var targetVol = vol || currentVolume();
    selectedVol = targetVol;
    largeState.running = true;
    largeState.scannedVol = targetVol;
    if (dom.largeBtn) { dom.largeBtn.disabled = true; }
    ui.clear(dom.largeTableBody);
    ui.clear(dom.largeTableEmpty);
    dom.largeTableWrap.hidden = true;
    dom.largeSummary.textContent = '';
    dom.largeTableEmpty.appendChild(ui.emptyState({
      icon: 'icon-search',
      i18n: 'explorer.large.scanning'
    }));

    api.largeFilesFind(targetVol, largeState.minMb, 100).then(function (res) {
      largeState.running = false;
      if (dom.largeBtn) { dom.largeBtn.disabled = false; }
      largeState.files = (res && res.files) || [];
      largeState.totalSize = (res && res.total_bytes) || 0;
      renderLargeFiles();
    }, function (err) {
      largeState.running = false;
      if (dom.largeBtn) { dom.largeBtn.disabled = false; }
      ui.clear(dom.largeTableEmpty);
      dom.largeTableEmpty.appendChild(ui.emptyState({
        icon: 'icon-caution',
        text: errText(err)
      }));
    });
  }

  function renderLargeFiles() {
    if (!dom || !dom.largeTableBody) { return; }
    ui.clear(dom.largeTableBody);
    ui.clear(dom.largeTableEmpty);

    var filtered = largeState.files.filter(function (f) {
      if (largeState.cat === 'all') { return true; }
      return f.category === largeState.cat;
    });

    if (!filtered.length) {
      dom.largeTableWrap.hidden = true;
      dom.largeSummary.textContent = '';
      dom.largeTableEmpty.appendChild(ui.emptyState({
        icon: 'icon-disk',
        i18n: 'explorer.large.empty'
      }));
      return;
    }

    var totalBytes = filtered.reduce(function (sum, f) { return sum + nz(f.size); }, 0);
    dom.largeSummary.textContent = i18n.t('explorer.large.summary', {
      count: i18n.fmtInt(filtered.length),
      total: i18n.fmtBytes(totalBytes),
      volume: currentVolume()
    });

    dom.largeTableWrap.hidden = false;
    for (var i = 0; i < filtered.length; i += 1) {
      var f = filtered[i];
      var nid = f.node_id;
      var tr = ui.el('tr', { class: 'dx__tr' }, [
        ui.el('td', { class: 'dx__td dx__td--name' }, [
          ui.el('div', { class: 'dx__vol-body' }, [
            ui.el('span', { class: 'dx__name', text: f.name }),
            ui.el('span', { class: 'dx__vol-meta mono', text: f.path })
          ])
        ]),
        ui.el('td', { class: 'dx__td' }, [
          ui.el('span', { class: 'dx__badge', text: categoryLabel(f.category) })
        ]),
        ui.el('td', { class: 'dx__td num', text: i18n.fmtBytes(f.size) }),
        ui.el('td', { class: 'dx__td num', text: i18n.fmtDate(f.mtime) }),
        ui.el('td', { class: 'dx__td dx__td--act' }, [
          ui.btn({
            icon: 'icon-explorer',
            label: 'explorer.row.reveal',
            variant: 'ghost',
            size: 'sm',
            on: { click: (function (id) { return function () { reveal(id); }; })(nid) }
          })
        ])
      ]);
      dom.largeTableBody.appendChild(tr);
    }
  }

  /* --- Smart Duplicate Finder (Phase 2) --------------------------------------- */

  function scanDuplicates(vol) {
    var targetVol = vol || currentVolume();
    selectedVol = targetVol;
    dupesState.running = true;
    dupesState.scannedVol = targetVol;
    if (dom.dupesBtn) { dom.dupesBtn.disabled = true; }
    ui.clear(dom.dupesList);
    ui.clear(dom.dupesEmpty);
    dom.dupesActions.hidden = true;
    dom.dupesEmpty.appendChild(ui.emptyState({
      icon: 'icon-search',
      i18n: 'explorer.dupes.scanning'
    }));

    api.duplicatesFind(targetVol, dupesState.minKb, 50).then(function (res) {
      dupesState.running = false;
      if (dom.dupesBtn) { dom.dupesBtn.disabled = false; }
      dupesState.groups = (res && res.groups) || [];
      dupesState.totalWasted = nz(
        res && (typeof res.total_wasted === 'number' ? res.total_wasted : res.total_wasted_bytes)
      );
      var countedFiles = 0;
      dupesState.selectedIds = {};
      for (var g = 0; g < dupesState.groups.length; g += 1) {
        var items = dupesState.groups[g].items || [];
        countedFiles += items.length;
        for (var it = 0; it < items.length; it += 1) {
          if (!items[it].suggested_keep) {
            dupesState.selectedIds[items[it].node_id] = true;
          }
        }
      }
      dupesState.totalFiles = nz(
        res && typeof res.total_duplicate_files === 'number'
          ? res.total_duplicate_files
          : countedFiles
      );
      renderDuplicates();
    }, function (err) {
      dupesState.running = false;
      if (dom.dupesBtn) { dom.dupesBtn.disabled = false; }
      ui.clear(dom.dupesEmpty);
      dom.dupesEmpty.appendChild(ui.emptyState({
        icon: 'icon-caution',
        text: errText(err)
      }));
    });
  }

  function updateDupesActionBar() {
    if (!dom || !dom.dupesDeleteBtn) { return; }
    var count = 0;
    for (var k in dupesState.selectedIds) {
      if (dupesState.selectedIds[k]) { count += 1; }
    }
    dom.dupesDeleteBtn.disabled = count === 0;
    var text = i18n.t('explorer.dupes.delete_btn', {
      count: i18n.fmtInt(count)
    });
    if (dom.dupesDeleteLabel) {
      dom.dupesDeleteLabel.textContent = text;
    } else {
      dom.dupesDeleteBtn.textContent = text;
    }
  }

  function renderDuplicates() {
    if (!dom || !dom.dupesList) { return; }
    ui.clear(dom.dupesList);
    ui.clear(dom.dupesEmpty);

    if (!dupesState.groups.length) {
      dom.dupesActions.hidden = true;
      dom.dupesEmpty.appendChild(ui.emptyState({
        icon: 'icon-disk',
        i18n: 'explorer.dupes.empty'
      }));
      return;
    }

    dom.dupesActions.hidden = false;
    dom.dupesSummary.textContent = i18n.t('explorer.dupes.summary', {
      groups: i18n.fmtInt(dupesState.groups.length),
      files: i18n.fmtInt(dupesState.totalFiles),
      wasted: i18n.fmtBytes(dupesState.totalWasted)
    });
    updateDupesActionBar();

    for (var i = 0; i < dupesState.groups.length; i += 1) {
      var grp = dupesState.groups[i];
      var grpSize = typeof grp.size === 'number' ? grp.size : grp.file_size;
      var grpWasted = typeof grp.wasted_size === 'number' ? grp.wasted_size : grp.wasted_bytes;
      var card = ui.el('div', { class: 'dx__dupe-group' }, [
        ui.el('div', {
          class: 'dx__dupe-header num',
          text: i18n.t('explorer.dupes.group_head', {
            idx: i18n.fmtInt(i + 1),
            size: i18n.fmtBytes(grpSize),
            wasted: i18n.fmtBytes(grpWasted)
          })
        })
      ]);

      var items = grp.items || [];
      for (var j = 0; j < items.length; j += 1) {
        var item = items[j];
        var nid = item.node_id;
        var isKeep = !!item.suggested_keep;
        var chk = ui.el('input', {
          type: 'checkbox',
          checked: !isKeep && !!dupesState.selectedIds[nid],
          disabled: isKeep,
          on: {
            change: (function (id) {
              return function (ev) {
                dupesState.selectedIds[id] = ev.target.checked;
                updateDupesActionBar();
              };
            })(nid)
          }
        });

        var rowChildren = [
          chk,
          ui.el('div', { class: 'dx__dupe-meta' }, [
            ui.el('span', { class: 'dx__name mono', text: item.path }),
            ui.el('span', { class: 'dx__vol-meta num', text: i18n.fmtDate(item.mtime) })
          ])
        ];

        if (isKeep) {
          rowChildren.push(ui.el('span', {
            class: 'dx__badge',
            text: i18n.t('explorer.dupes.keep_badge')
          }));
        }

        rowChildren.push(ui.btn({
          icon: 'icon-explorer',
          label: 'explorer.row.reveal',
          variant: 'ghost',
          size: 'sm',
          on: { click: (function (id) { return function () { reveal(id); }; })(nid) }
        }));

        card.appendChild(ui.el('div', { class: 'dx__dupe-row' }, rowChildren));
      }
      dom.dupesList.appendChild(card);
    }
  }

  function deleteSelectedDupes() {
    var toDelete = [];
    for (var k in dupesState.selectedIds) {
      if (dupesState.selectedIds[k]) { toDelete.push(k); }
    }
    if (!toDelete.length) { return; }

    ui.confirm({
      danger: true,
      i18n: 'explorer.dupes.confirm_title',
      body: 'explorer.dupes.confirm_body',
      confirmKey: 'action.confirm'
    }).then(function (ok) {
      if (!ok) { return; }
      api.duplicatesDelete(toDelete).then(function (res) {
        ui.toast(i18n.t('explorer.dupes.deleted_ok', {
          count: i18n.fmtInt((res && res.deleted) || 0),
          freed: i18n.fmtBytes((res && res.freed) || 0)
        }), { kind: 'success' });
        scanDuplicates(currentVolume());
      }, function (err) { ui.showError(err); });
    });
  }

  /* --- AI Agent Brain & Artifact Analyzer ------------------------------------- */

  function effectiveAgentVerdict(it) {
    var ai = agentsState.aiVerdicts[it.node_id];
    return ai ? ai.verdict : it.recommendation;
  }

  function isAgentSelectable(it) {
    if (it.is_active === true || it.is_protected === true || it.kind === 'knowledge_store') {
      return false;
    }
    var ai = agentsState.aiVerdicts[it.node_id];
    if (ai) {
      return ai.verdict !== 'keep';
    }
    return it.recommendation !== 'keep';
  }

  function activeAdvisorInfo() {
    var list = agentsState.advisorBackends || [];
    var cur = agentsState.advisorBackend || '';
    for (var i = 0; i < list.length; i += 1) {
      if (list[i] && list[i].id === cur) { return list[i]; }
    }
    return null;
  }

  function stopAiTickTimer() {
    if (agentsAiTickTimer !== null) {
      window.clearInterval(agentsAiTickTimer);
      agentsAiTickTimer = null;
    }
  }

  function formatAiRunningText() {
    if (agentsState.aiCancelling) {
      return i18n.t('explorer.stopping');
    }
    if (agentsState.aiAutoCleaning) {
      return i18n.t('explorer.agents.ai_auto_cleaning', {
        count: i18n.fmtInt(nz(agentsState.aiProgressTotal))
      });
    }
    var info = activeAdvisorInfo();
    var bLabel = (info ? (i18n.pickField(info, 'label') || info.id) : agentsState.advisorBackend) || '';
    var chosenMdl = agentsState.advisorModel || (info && info.selected_model) || '';
    if (chosenMdl) { bLabel = bLabel + ' / ' + chosenMdl; }
    var total = nz(agentsState.aiProgressTotal);
    if (!total) {
      return i18n.t('explorer.agents.ai_running');
    }
    var sec = agentsState.aiStartedAt
      ? Math.max(0, Math.floor((Date.now() - agentsState.aiStartedAt) / 1000))
      : 0;
    var key = agentsState.aiAutoMode
      ? 'explorer.agents.ai_auto_running'
      : 'explorer.agents.ai_running_prog';
    return i18n.t(key, {
      backend: bLabel,
      done: i18n.fmtInt(nz(agentsState.aiProgressDone)),
      total: i18n.fmtInt(total),
      sec: i18n.fmtInt(sec)
    });
  }

  function startAiTickTimer() {
    stopAiTickTimer();
    agentsAiTickTimer = window.setInterval(function () {
      if (!agentsState.aiRunning) {
        stopAiTickTimer();
        return;
      }
      if (dom && dom.agentsAiStatusSpan) {
        dom.agentsAiStatusSpan.textContent = formatAiRunningText();
      }
    }, 1000);
  }

  function rebuildAgentModelOptions() {
    if (!dom || !dom.agentsAiModelSelect) { return; }
    var info = activeAdvisorInfo();
    var sel = dom.agentsAiModelSelect;
    ui.clear(sel);
    if (!info) {
      sel.appendChild(ui.el('option', { value: '', i18n: 'explorer.agents.ai_model_auto' }));
      sel.value = '';
      sel.disabled = true;
      i18n.apply(sel);
      return;
    }
    var savedMap = agentsState.advisorBackendModels || {};
    var savedForCur = savedMap[info.id] || '';
    var currentModel = agentsState.advisorModel || savedForCur || '';
    var models = (info.models && info.models.length) ? info.models : [];
    var defaultModel = info.selected_model || (models.length ? models[0] : '');
    var defOpt = defaultModel
      ? ui.el('option', {
        value: '',
        text: i18n.t('explorer.agents.ai_model_default', { model: defaultModel })
      })
      : ui.el('option', { value: '', i18n: 'explorer.agents.ai_model_auto' });
    sel.appendChild(defOpt);
    var seen = {};
    for (var i = 0; i < models.length; i += 1) {
      var m = String(models[i] || '').trim();
      if (!m || seen[m]) { continue; }
      seen[m] = true;
      var opt = ui.el('option', { value: m, text: m });
      if (m === currentModel) { opt.selected = true; }
      sel.appendChild(opt);
    }
    if (currentModel && !seen[currentModel]) {
      var extra = ui.el('option', { value: currentModel, text: currentModel });
      extra.selected = true;
      sel.appendChild(extra);
    }
    agentsState.advisorModel = currentModel;
    sel.value = currentModel;
    i18n.apply(sel);
  }

  function rebuildAgentAdvisorOptions() {
    if (!dom || !dom.agentsAiSelect) { return; }
    var list = agentsState.advisorBackends || [];
    var current = agentsState.advisorBackend || '';
    ui.clear(dom.agentsAiSelect);
    if (!list.length) {
      var noneOpt = ui.el('option', { value: '', i18n: 'explorer.agents.ai_none_installed' });
      noneOpt.selected = true;
      dom.agentsAiSelect.appendChild(noneOpt);
      agentsState.advisorBackend = '';
      agentsState.advisorModel = '';
      dom.agentsAiSelect.value = '';
      i18n.apply(dom.agentsAiSelect);
      rebuildAgentModelOptions();
      updateAgentsActionBar();
      return;
    }
    var foundCurrent = false;
    for (var j = 0; j < list.length; j += 1) {
      if (list[j] && list[j].id === current) { foundCurrent = true; break; }
    }
    if (!foundCurrent) {
      current = list[0].id;
      agentsState.advisorBackend = current;
    }
    for (var i = 0; i < list.length; i += 1) {
      var b = list[i];
      var lbl = i18n.pickField(b, 'label') || b.id;
      var detailText = b.selected_model || b.detail || '';
      var suffix = detailText ? (' (' + detailText + ')') : '';
      var opt = ui.el('option', { value: b.id, text: lbl + suffix });
      if (b.id === current) { opt.selected = true; }
      dom.agentsAiSelect.appendChild(opt);
    }
    dom.agentsAiSelect.value = current;
    var savedMap = agentsState.advisorBackendModels || {};
    agentsState.advisorModel = savedMap[current] || '';
    i18n.apply(dom.agentsAiSelect);
    rebuildAgentModelOptions();
    updateAgentsActionBar();
  }

  function loadAgentAdvisorStatus(refresh) {
    if (!api || typeof api.agentAdvisorStatus !== 'function') { return; }
    var seq = ++advisorStatusSeq;
    api.agentAdvisorStatus(refresh === true).then(function (data) {
      if (seq !== advisorStatusSeq) { return; }
      agentsState.advisorLoaded = true;
      agentsState.advisorBackends = (data && data.backends) || [];
      if (data && data.config) {
        agentsState.advisorMaxBatch = nz(data.config.max_batch) || 12;
        agentsState.advisorBackendModels = (data.config.backend_models &&
          typeof data.config.backend_models === 'object')
          ? data.config.backend_models
          : {};
      }
      if (!agentsState.aiRunning) {
        var picked = (data && data.selected_backend) ||
          (data && data.config && data.config.backend) || '';
        agentsState.advisorBackend = picked;
        agentsState.advisorModel = (picked && agentsState.advisorBackendModels[picked]) ||
          (data && data.config && data.config.backend === picked ? (data.config.model || '') : '');
      }
      rebuildAgentAdvisorOptions();
    }, function () {
      if (seq !== advisorStatusSeq) { return; }
      agentsState.advisorLoaded = true;
      rebuildAgentAdvisorOptions();
    });
  }

  function renderAgentsAiBar() {
    if (!dom || !dom.agentsAiBar) { return; }
    ui.clear(dom.agentsAiBar);
    dom.agentsAiStatusSpan = null;
    if (agentsState.aiRunning) {
      dom.agentsAiBar.hidden = false;
      var span = ui.el('span', { text: formatAiRunningText() });
      dom.agentsAiStatusSpan = span;
      dom.agentsAiBar.appendChild(span);
      if (!agentsState.aiAutoCleaning) {
        dom.agentsAiBar.appendChild(ui.btn({
          icon: 'icon-stop',
          i18n: 'action.stop',
          variant: 'danger',
          size: 'sm',
          disabled: !!agentsState.aiCancelling,
          on: { click: cancelAdviseAgents }
        }));
      }
      i18n.apply(dom.agentsAiBar);
      return;
    }
    if (agentsState.aiAutoSummary) {
      dom.agentsAiBar.hidden = false;
      dom.agentsAiBar.appendChild(ui.el('span', { text: agentsState.aiAutoSummary }));
      return;
    }
    var meta = agentsState.aiMeta;
    if (!meta || !meta.analyzed_count) {
      dom.agentsAiBar.hidden = true;
      return;
    }
    dom.agentsAiBar.hidden = false;
    var backendLabel = i18n.pickField(meta, 'backend_label') || meta.backend_used || '';
    if (meta.model_used) { backendLabel = backendLabel + ' / ' + meta.model_used; }
    var totalCount = agentsState.items ? agentsState.items.length : 0;
    var verifiedCount = Object.keys(agentsState.aiVerdicts || {}).length;
    var msgText = i18n.t('explorer.agents.ai_done', {
      backend: backendLabel,
      count: i18n.fmtInt(nz(meta.analyzed_count)),
      safe: i18n.fmtInt(nz(meta.safe_count)),
      review: i18n.fmtInt(nz(meta.review_count)),
      keep: i18n.fmtInt(nz(meta.keep_count))
    });
    if (totalCount > verifiedCount) {
      msgText = msgText + ' · ' + i18n.t('explorer.agents.ai_coverage', {
        done: i18n.fmtInt(verifiedCount),
        total: i18n.fmtInt(totalCount)
      });
    }
    dom.agentsAiBar.appendChild(ui.el('span', { text: msgText }));
    i18n.apply(dom.agentsAiBar);
  }

  function needsAiUpgrade(nodeId) {
    var v = agentsState.aiVerdicts[nodeId];
    if (!v) { return true; }
    var want = agentsState.advisorBackend || '';
    if (want && v.backend_used && v.backend_used !== want) { return true; }
    var wantModel = agentsState.advisorModel || '';
    if (wantModel && v.model_used && v.model_used !== wantModel) { return true; }
    return false;
  }

  function pickIdsForAiAdvice(singleNodeId) {
    if (singleNodeId) { return [singleNodeId]; }
    var list = filteredAgentItems();
    var cap = agentsState.advisorMaxBatch || 12;
    var chosen = [];
    var seen = {};
    for (var i = 0; i < list.length; i += 1) {
      var it = list[i];
      if (agentsState.selectedIds[it.node_id] && !seen[it.node_id]) {
        seen[it.node_id] = true;
        chosen.push(it.node_id);
      }
    }
    if (chosen.length) {
      if (chosen.length > cap) {
        var selUnanalyzed = chosen.filter(function (id) { return !agentsState.aiVerdicts[id]; });
        if (selUnanalyzed.length) {
          return selUnanalyzed.slice(0, cap);
        }
        var selUpgrade = chosen.filter(needsAiUpgrade);
        if (selUpgrade.length) {
          return selUpgrade.slice(0, cap);
        }
      }
      return chosen.slice(0, cap);
    }
    /* No manual selection: step through un-analyzed rows batch by batch first,
       then rows analyzed by a different backend (e.g. upgrading offline verdicts
       after selecting a real agent/LLM), prioritizing 'review' then size. */
    var unanalyzed = [];
    var upgradeable = [];
    for (var u = 0; u < list.length; u += 1) {
      var nid = list[u].node_id;
      if (!agentsState.aiVerdicts[nid]) {
        unanalyzed.push(list[u]);
      } else if (needsAiUpgrade(nid)) {
        upgradeable.push(list[u]);
      }
    }
    var pool = unanalyzed.length ? unanalyzed : (upgradeable.length ? upgradeable : list);
    var ranked = pool.slice().sort(function (a, b) {
      var pa = a.recommendation === 'review' ? 0 : (a.recommendation === 'safe_clean' ? 1 : 2);
      var pb = b.recommendation === 'review' ? 0 : (b.recommendation === 'safe_clean' ? 1 : 2);
      if (pa !== pb) { return pa - pb; }
      return nz(b.size) - nz(a.size);
    });
    for (var r = 0; r < ranked.length && chosen.length < cap; r += 1) {
      chosen.push(ranked[r].node_id);
    }
    return chosen;
  }

  function cancelAdviseAgents() {
    if (!agentsState.aiRunning || agentsState.aiCancelling) { return; }
    var targetSeq = agentsAiSeq;
    agentsState.aiCancelling = true;
    renderAgentsAiBar();
    if (!api || typeof api.agentAdviseCancel !== 'function') {
      agentsAiSeq += 1;
      stopAiTickTimer();
      agentsState.aiRunning = false;
      agentsState.aiCancelling = false;
      agentsState.aiAutoMode = false;
      agentsState.aiAutoCleaning = false;
      renderAgents();
      ui.toast(i18n.t('explorer.agents.ai_cancelled'), { kind: 'info' });
      return;
    }
    var attemptCancel = function (retriesLeft) {
      api.agentAdviseCancel().then(function (res) {
        if (targetSeq !== agentsAiSeq || !agentsState.aiRunning) { return; }
        /* If Stop was clicked before Python registered the cancel handle, retry
           briefly; otherwise settle cleanly so the UI never stays stuck disabled. */
        if (res && res.was_running === false) {
          if (retriesLeft > 0) {
            window.setTimeout(function () {
              if (targetSeq === agentsAiSeq && agentsState.aiRunning && agentsState.aiCancelling) {
                attemptCancel(retriesLeft - 1);
              }
            }, 80);
          } else {
            agentsAiSeq += 1;
            stopAiTickTimer();
            agentsState.aiRunning = false;
            agentsState.aiCancelling = false;
            agentsState.aiAutoMode = false;
            agentsState.aiAutoCleaning = false;
            renderAgents();
            ui.toast(i18n.t('explorer.agents.ai_cancelled'), { kind: 'info' });
          }
        }
      }, function () {
        if (targetSeq !== agentsAiSeq) { return; }
        agentsAiSeq += 1;
        stopAiTickTimer();
        agentsState.aiRunning = false;
        agentsState.aiCancelling = false;
        agentsState.aiAutoMode = false;
        agentsState.aiAutoCleaning = false;
        renderAgents();
      });
    };
    attemptCancel(2);
  }

  function applyChunkVerdicts(verdictMap) {
    var byId = {};
    for (var j = 0; j < agentsState.items.length; j += 1) {
      byId[agentsState.items[j].node_id] = agentsState.items[j];
    }
    var keys = Object.keys(verdictMap || {});
    for (var i = 0; i < keys.length; i += 1) {
      var nid = keys[i];
      var v = verdictMap[nid];
      agentsState.aiVerdicts[nid] = v;
      var item = byId[nid];
      if (v && v.verdict === 'safe_clean' && !v.guard_clamped && item && isAgentSelectable(item)) {
        agentsState.selectedIds[nid] = true;
      } else {
        delete agentsState.selectedIds[nid];
      }
    }
  }

  function runAdvisorBatches(ids, opts) {
    var chosenAgent = agentsState.advisorBackend || '';
    var chosenModel = agentsState.advisorModel || '';
    var info = activeAdvisorInfo();
    var isFastHttp = !!(info && (info.kind === 'router_llm' || info.kind === 'local_llm' ||
      info.kind === 'api_llm'));
    var cap = agentsState.advisorMaxBatch || 12;
    var chunkSize = isFastHttp ? Math.min(6, cap) : cap;
    var seq = ++agentsAiSeq;
    var scanToken = agentsSeq;
    var autoMode = !!(opts && opts.autoMode);

    agentsState.aiRunning = true;
    agentsState.aiCancelling = false;
    agentsState.aiAutoMode = autoMode;
    agentsState.aiAutoCleaning = false;
    agentsState.aiAutoSummary = '';
    agentsState.aiProgressDone = 0;
    agentsState.aiProgressTotal = ids.length;
    agentsState.aiStartedAt = Date.now();
    renderAgentsAiBar();
    updateAgentsActionBar();
    startAiTickTimer();

    var agg = {
      backend_used: chosenAgent,
      backend_label_vi: info ? info.label_vi : chosenAgent,
      backend_label_en: info ? info.label_en : chosenAgent,
      model_used: chosenModel || (info && info.selected_model) || '',
      analyzed_count: 0,
      safe_count: 0,
      review_count: 0,
      keep_count: 0
    };

    var offset = 0;
    function nextChunk() {
      if (seq !== agentsAiSeq || scanToken !== agentsSeq) { return; }
      if (agentsState.aiCancelling) {
        stopAiTickTimer();
        agentsState.aiRunning = false;
        agentsState.aiCancelling = false;
        agentsState.aiAutoMode = false;
        agentsState.aiAutoCleaning = false;
        renderAgents();
        ui.toast(i18n.t('explorer.agents.ai_cancelled'), { kind: 'info' });
        return;
      }
      if (offset >= ids.length) {
        stopAiTickTimer();
        agentsState.aiMeta = agg;
        if (opts && typeof opts.onComplete === 'function') {
          opts.onComplete(seq, scanToken, agg);
        } else {
          agentsState.aiRunning = false;
          agentsState.aiAutoMode = false;
          renderAgents();
        }
        return;
      }
      var slice = ids.slice(offset, offset + chunkSize);
      offset += slice.length;
      api.agentAdvise(slice, chosenAgent, chosenModel || null).then(function (res) {
        if (seq !== agentsAiSeq || scanToken !== agentsSeq) { return; }
        if ((res && res.cancelled) || agentsState.aiCancelling) {
          stopAiTickTimer();
          agentsState.aiRunning = false;
          agentsState.aiCancelling = false;
          agentsState.aiAutoMode = false;
          agentsState.aiAutoCleaning = false;
          renderAgents();
          ui.toast(i18n.t('explorer.agents.ai_cancelled'), { kind: 'info' });
          return;
        }
        var map = (res && res.verdicts) || {};
        applyChunkVerdicts(map);
        agentsState.aiProgressDone = Math.min(ids.length, offset);
        if (res) {
          agg.backend_used = res.backend_used || agg.backend_used;
          agg.backend_label_vi = res.backend_label_vi || agg.backend_label_vi;
          agg.backend_label_en = res.backend_label_en || agg.backend_label_en;
          agg.model_used = res.model_used || agg.model_used;
          agg.analyzed_count += nz(res.analyzed_count);
          agg.safe_count += nz(res.safe_count);
          agg.review_count += nz(res.review_count);
          agg.keep_count += nz(res.keep_count);
        }
        agentsState.aiMeta = agg;
        renderAgents();
        nextChunk();
      }, function (err) {
        if (seq !== agentsAiSeq || scanToken !== agentsSeq) { return; }
        stopAiTickTimer();
        agentsState.aiRunning = false;
        agentsState.aiCancelling = false;
        agentsState.aiAutoMode = false;
        agentsState.aiAutoCleaning = false;
        renderAgents();
        ui.showError(err);
      });
    }
    nextChunk();
  }

  function adviseAgents(singleNodeId) {
    if (agentsState.running || agentsState.cleaning || agentsState.aiRunning) { return; }
    if (!api || typeof api.agentAdvise !== 'function') { return; }
    var chosenAgent = agentsState.advisorBackend || '';
    if (!chosenAgent) {
      ui.toast(i18n.t('explorer.agents.ai_none_installed'), { kind: 'warn' });
      return;
    }
    var ids = pickIdsForAiAdvice(singleNodeId);
    if (!ids.length) {
      ui.toast(i18n.t('explorer.agents.ai_no_items'), { kind: 'warn' });
      return;
    }
    runAdvisorBatches(ids, { autoMode: false });
  }

  function isPureDeterministicBloat(row) {
    if (!row || !isAgentSelectable(row)) { return false; }
    if (agentsState.aiVerdicts[row.node_id]) { return false; }
    if (row.kind !== 'generated_bloat' && row.kind !== 'temp_cache') { return false; }
    if (row.recommendation !== 'safe_clean' || nz(row.score) < 85) { return false; }
    var prof = row.profile || {};
    return nz(prof.knowledge_bytes) === 0 && nz(prof.binary_bytes) === 0;
  }

  function pickCandidatesForAutoClean() {
    var list = filteredAgentItems();
    var maxTotal = 200;
    var picked = [];
    var seen = {};
    for (var i = 0; i < list.length; i += 1) {
      var it = list[i];
      if (agentsState.selectedIds[it.node_id] && isAgentSelectable(it) && !seen[it.node_id]) {
        seen[it.node_id] = true;
        picked.push(it);
      }
    }
    if (picked.length) { return picked.slice(0, maxTotal); }
    var pool = list.filter(function (row) {
      return isAgentSelectable(row) && effectiveAgentVerdict(row) !== 'keep';
    });
    pool.sort(function (a, b) {
      var da = isPureDeterministicBloat(a) ? 0 : (a.recommendation === 'safe_clean' ? 1 : 2);
      var db = isPureDeterministicBloat(b) ? 0 : (b.recommendation === 'safe_clean' ? 1 : 2);
      if (da !== db) { return da - db; }
      return nz(b.size) - nz(a.size);
    });
    return pool.slice(0, maxTotal);
  }

  function runPlannedCleanPass(ids, mode) {
    if (!ids.length) {
      return Promise.resolve({ deleted: 0, freed: 0, skipped: 0 });
    }
    return api.agentCleanPlan(ids, mode).then(function (plan) {
      if (!plan || !plan.runnable_count) {
        return { deleted: 0, freed: 0, skipped: nz(plan && plan.skipped_count) };
      }
      return api.agentCleanExecute(plan.token).then(function (out) {
        return {
          deleted: nz(out && out.deleted_items),
          freed: nz(out && out.reclaimed_bytes),
          skipped: nz(plan.skipped_count)
        };
      });
    });
  }

  function autoCleanWithAgent() {
    if (agentsState.running || agentsState.cleaning || agentsState.aiRunning) { return; }
    var candidates = pickCandidatesForAutoClean();
    if (!candidates.length) {
      ui.toast(i18n.t('explorer.agents.ai_no_items'), { kind: 'warn' });
      return;
    }
    var chosenAgent = agentsState.advisorBackend || '';
    var info = activeAdvisorInfo();
    var isFastHttp = !!(info && (info.kind === 'router_llm' || info.kind === 'local_llm' ||
      info.kind === 'api_llm'));
    var aiCap = isFastHttp ? 60 : Math.max(agentsState.advisorMaxBatch || 12, 24);

    var pureBloatIds = [];
    var toInspect = [];
    for (var i = 0; i < candidates.length; i += 1) {
      var row = candidates[i];
      if (isPureDeterministicBloat(row)) {
        pureBloatIds.push(row.node_id);
      } else if (chosenAgent && needsAiUpgrade(row.node_id) && toInspect.length < aiCap) {
        toInspect.push(row.node_id);
      }
    }

    if (!chosenAgent && !pureBloatIds.length) {
      ui.toast(i18n.t('explorer.agents.ai_none_installed'), { kind: 'warn' });
      return;
    }

    function executeApproved(seq, scanToken) {
      if (seq !== agentsAiSeq || scanToken !== agentsSeq || agentsState.aiCancelling) {
        stopAiTickTimer();
        agentsState.aiRunning = false;
        agentsState.aiAutoMode = false;
        agentsState.aiAutoCleaning = false;
        renderAgents();
        return;
      }
      var directIds = [];
      var aiSafeIds = [];
      for (var k = 0; k < candidates.length; k += 1) {
        var cRow = candidates[k];
        if (!isAgentSelectable(cRow)) {
          delete agentsState.selectedIds[cRow.node_id];
          continue;
        }
        var v = agentsState.aiVerdicts[cRow.node_id];
        if (v && v.verdict === 'safe_clean' && !v.guard_clamped) {
          aiSafeIds.push(cRow.node_id);
          agentsState.selectedIds[cRow.node_id] = true;
        } else if (!v && isPureDeterministicBloat(cRow)) {
          directIds.push(cRow.node_id);
          agentsState.selectedIds[cRow.node_id] = true;
        } else {
          delete agentsState.selectedIds[cRow.node_id];
        }
      }
      var totalApproved = directIds.length + aiSafeIds.length;
      var protectedCount = Math.max(0, candidates.length - totalApproved);
      if (!totalApproved) {
        agentsState.aiRunning = false;
        agentsState.aiAutoMode = false;
        agentsState.aiAutoCleaning = false;
        agentsState.aiAutoSummary = i18n.t('explorer.agents.ai_auto_none_safe', {
          checked: i18n.fmtInt(candidates.length)
        });
        renderAgents();
        ui.toast(agentsState.aiAutoSummary, { kind: 'info' });
        return;
      }

      agentsState.aiAutoCleaning = true;
      agentsState.aiProgressTotal = totalApproved;
      agentsState.cleaning = true;
      renderAgentsAiBar();
      updateAgentsActionBar();

      runPlannedCleanPass(directIds, 'hard').then(function (r1) {
        if (seq !== agentsAiSeq || scanToken !== agentsSeq) { return null; }
        return runPlannedCleanPass(aiSafeIds, 'auto_ai').then(function (r2) {
          return {
            deleted: r1.deleted + r2.deleted,
            freed: r1.freed + r2.freed,
            skipped: r1.skipped + r2.skipped
          };
        });
      }).then(function (sum) {
        agentsState.aiRunning = false;
        agentsState.aiAutoMode = false;
        agentsState.aiAutoCleaning = false;
        agentsState.cleaning = false;
        if (!sum) {
          renderAgents();
          return;
        }
        if (!sum.deleted && !sum.freed) {
          agentsState.aiAutoSummary = i18n.t('explorer.agents.ai_auto_none_safe', {
            checked: i18n.fmtInt(candidates.length)
          });
          renderAgents();
          ui.toast(agentsState.aiAutoSummary, { kind: 'info' });
          return;
        }
        var summaryMsg = i18n.t('explorer.agents.ai_auto_cleaned_ok', {
          cleaned: i18n.fmtInt(sum.deleted),
          freed: i18n.fmtBytes(sum.freed),
          protected: i18n.fmtInt(protectedCount + sum.skipped)
        });
        ui.toast(summaryMsg, { kind: 'success' });
        loadVolumes(true);
        scanAgents(summaryMsg);
      }, function (err) {
        agentsState.aiRunning = false;
        agentsState.aiAutoMode = false;
        agentsState.aiAutoCleaning = false;
        agentsState.cleaning = false;
        renderAgents();
        ui.showError(err);
      });
    }

    if (toInspect.length && chosenAgent && api && typeof api.agentAdvise === 'function') {
      runAdvisorBatches(toInspect, {
        autoMode: true,
        onComplete: function (seq, scanToken) {
          executeApproved(seq, scanToken);
        }
      });
    } else {
      var seqNow = ++agentsAiSeq;
      agentsState.aiRunning = true;
      agentsState.aiAutoMode = true;
      executeApproved(seqNow, agentsSeq);
    }
  }

  function syncAgentsProjectToggle() {
    if (!dom || !dom.agentsProjChk) { return; }
    var singleVol = agentsState.volFilter !== 'all';
    dom.agentsProjChk.disabled = singleVol;
    dom.agentsProjChk.checked = singleVol ? true : !!agentsState.includeProjects;
    if (dom.agentsProjLabel) {
      dom.agentsProjLabel.classList.toggle('is-disabled', singleVol);
      dom.agentsProjLabel.title = singleVol
        ? i18n.t('explorer.agents.include_projects_auto')
        : '';
    }
  }

  function scanAgents(preserveSummary) {
    var seq = ++agentsSeq;
    var wasAiRunning = agentsState.aiRunning;
    agentsAiSeq += 1;
    stopAiTickTimer();
    agentsState.selectedIds = {};
    agentsState.aiVerdicts = {};
    agentsState.aiMeta = null;
    agentsState.aiRunning = false;
    agentsState.aiCancelling = false;
    agentsState.aiAutoMode = false;
    agentsState.aiAutoCleaning = false;
    agentsState.aiAutoSummary = typeof preserveSummary === 'string' ? preserveSummary : '';
    if (wasAiRunning && api && typeof api.agentAdviseCancel === 'function') {
      api.agentAdviseCancel().then(function () {}, function () {});
    }
    agentsState.items = [];
    agentsState.totalBytes = 0;
    agentsState.safeBytes = 0;
    agentsState.reviewBytes = 0;
    agentsState.activeCount = 0;
    agentsState.byAgent = {};
    agentsState.error = null;
    if (dom && dom.agentsScanBtn) { dom.agentsScanBtn.disabled = true; }

    if (agentsState.running) {
      agentsPending = true;
      renderAgents();
      return;
    }

    agentsState.running = true;
    agentsPending = false;
    renderAgents();
    var scope = agentsState.volFilter !== 'all'
      ? agentsState.volFilter
      : (agentsState.includeProjects ? 'all' : 'agents');
    api.agentAnalyze(scope, 64).then(function (res) {
      agentsState.running = false;
      if (agentsPending || seq !== agentsSeq) {
        agentsPending = false;
        scanAgents();
        return;
      }
      agentsState.scanned = true;
      agentsState.error = null;
      if (dom && dom.agentsScanBtn) { dom.agentsScanBtn.disabled = false; }
      agentsState.items = (res && res.items) || [];
      agentsState.totalBytes = nz(res && res.total_bytes);
      agentsState.safeBytes = nz(res && res.safe_reclaimable_bytes);
      agentsState.reviewBytes = nz(res && res.review_bytes);
      agentsState.activeCount = nz(res && res.active_count);
      agentsState.byAgent = (res && res.by_agent) || {};
      rebuildAgentFilterOptions();
      renderAgents();
    }, function (err) {
      agentsState.running = false;
      if (agentsPending || seq !== agentsSeq) {
        agentsPending = false;
        scanAgents();
        return;
      }
      agentsState.scanned = false;
      agentsState.error = err;
      if (dom && dom.agentsScanBtn) { dom.agentsScanBtn.disabled = false; }
      renderAgents();
    });
  }

  function rebuildAgentVolOptions() {
    if (!dom || !dom.agentsVolSelect) { return; }
    var current = agentsState.volFilter || 'all';
    ui.clear(dom.agentsVolSelect);
    var allOpt = ui.el('option', {
      value: 'all',
      i18n: 'explorer.agents.vol_all'
    });
    if (current === 'all') { allOpt.selected = true; }
    dom.agentsVolSelect.appendChild(allOpt);
    var list = vols || [];
    var hasCur = current === 'all';
    for (var i = 0; i < list.length; i += 1) {
      var ltr = list[i].letter;
      var opt = ui.el('option', { value: ltr, text: ltr + ':' });
      if (ltr === current) { opt.selected = true; hasCur = true; }
      dom.agentsVolSelect.appendChild(opt);
    }
    if (!hasCur) {
      var extraOpt = ui.el('option', { value: current, text: current + ':' });
      extraOpt.selected = true;
      dom.agentsVolSelect.appendChild(extraOpt);
    }
    dom.agentsVolSelect.value = current;
    i18n.apply(dom.agentsVolSelect);
    syncAgentsProjectToggle();
  }

  function rebuildAgentFilterOptions() {
    if (!dom || !dom.agentsAgentSelect) { return; }
    var current = agentsState.agentFilter;
    ui.clear(dom.agentsAgentSelect);
    dom.agentsAgentSelect.appendChild(ui.el('option', {
      value: 'all',
      i18n: 'explorer.agents.agent_all'
    }));
    var seen = {};
    for (var i = 0; i < agentsState.items.length; i += 1) {
      var it = agentsState.items[i];
      if (!seen[it.agent]) {
        seen[it.agent] = it.agent_label || it.agent;
      }
    }
    var keys = Object.keys(seen).sort();
    for (var k = 0; k < keys.length; k += 1) {
      var opt = ui.el('option', { value: keys[k], text: seen[keys[k]] });
      if (keys[k] === current) { opt.selected = true; }
      dom.agentsAgentSelect.appendChild(opt);
    }
    if (!seen[current]) {
      agentsState.agentFilter = 'all';
      dom.agentsAgentSelect.value = 'all';
    }
    i18n.apply(dom.agentsAgentSelect);
  }

  function filteredAgentItems() {
    var needle = agentsState.searchText.trim().toLowerCase();
    return agentsState.items.filter(function (it) {
      var eff = effectiveAgentVerdict(it);
      if (agentsState.recFilter !== 'all' && eff !== agentsState.recFilter) {
        return false;
      }
      if (agentsState.agentFilter !== 'all' && it.agent !== agentsState.agentFilter) {
        return false;
      }
      if (!needle) { return true; }
      var ai = agentsState.aiVerdicts[it.node_id];
      var aiHay = ai
        ? (
          String(i18n.pickField(ai, 'summary') || '') + ' ' +
          String(i18n.pickField(ai, 'prediction') || '') + ' ' +
          String(i18n.pickField(ai, 'action') || '') + ' ' +
          ((ai.evidence_highlights || []).join(' '))
        )
        : '';
      var hay = (
        String(it.name || '') + ' ' +
        String(it.path || '') + ' ' +
        String(it.agent_label || '') + ' ' +
        String(it.workspace_path || '') + ' ' +
        String(i18n.pickField(it, 'reason') || '') + ' ' +
        aiHay
      ).toLowerCase();
      return hay.indexOf(needle) !== -1;
    });
  }

  function syncAgentSelection(list) {
    var visible = {};
    for (var i = 0; i < list.length; i += 1) {
      var it = list[i];
      if (isAgentSelectable(it)) {
        visible[it.node_id] = true;
      }
    }
    var next = {};
    for (var k in agentsState.selectedIds) {
      if (agentsState.selectedIds[k] && visible[k]) {
        next[k] = true;
      }
    }
    agentsState.selectedIds = next;
  }

  function updateAgentsActionBar(filtered) {
    if (!dom || !dom.agentsCleanBtn) { return; }
    var list = filtered || filteredAgentItems();
    var count = 0;
    var selBytes = 0;
    for (var i = 0; i < list.length; i += 1) {
      var it = list[i];
      if (agentsState.selectedIds[it.node_id] && isAgentSelectable(it)) {
        count += 1;
        selBytes += nz(it.size);
      }
    }
    var hasAgent = !!(agentsState.advisorBackends && agentsState.advisorBackends.length &&
      agentsState.advisorBackend);
    if (dom && dom.agentsAiSelect) {
      dom.agentsAiSelect.disabled = !hasAgent || agentsState.running || agentsState.cleaning ||
        agentsState.aiRunning;
    }
    if (dom && dom.agentsAiModelSelect) {
      dom.agentsAiModelSelect.disabled = !hasAgent || agentsState.running || agentsState.cleaning ||
        agentsState.aiRunning;
    }
    if (dom && dom.agentsAiRefreshBtn) {
      dom.agentsAiRefreshBtn.disabled = agentsState.running || agentsState.cleaning ||
        agentsState.aiRunning;
    }
    if (dom && dom.agentsAiBtn) {
      dom.agentsAiBtn.disabled = !list.length || !hasAgent || agentsState.running ||
        agentsState.cleaning || agentsState.aiRunning;
    }
    var hasPureBloat = false;
    for (var pb = 0; pb < list.length; pb += 1) {
      if (isPureDeterministicBloat(list[pb])) { hasPureBloat = true; break; }
    }
    if (dom && dom.agentsAutoCleanBtn) {
      dom.agentsAutoCleanBtn.disabled = !list.length || (!hasAgent && !hasPureBloat) ||
        agentsState.running || agentsState.cleaning || agentsState.aiRunning;
    }
    if (dom && dom.agentsDeleteModeSelect) {
      dom.agentsDeleteModeSelect.disabled = agentsState.running || agentsState.cleaning ||
        agentsState.aiRunning;
    }
    dom.agentsCleanBtn.disabled = count === 0 || agentsState.running || agentsState.cleaning || agentsState.aiRunning;
    if (dom.agentsCleanLabel) {
      dom.agentsCleanLabel.textContent = i18n.t('explorer.agents.clean_btn', {
        count: i18n.fmtInt(count),
        size: i18n.fmtBytes(selBytes)
      });
    }
    var listBytes = list.reduce(function (s, x) { return s + nz(x.size); }, 0);
    dom.agentsSummary.textContent = i18n.t('explorer.agents.summary', {
      count: i18n.fmtInt(list.length),
      total: i18n.fmtBytes(listBytes)
    });
  }

  function selectSafeAgents() {
    var list = filteredAgentItems();
    agentsState.selectedIds = {};
    for (var i = 0; i < list.length; i += 1) {
      var it = list[i];
      var ai = agentsState.aiVerdicts[it.node_id];
      var safeByAi = ai ? (ai.verdict === 'safe_clean' && !ai.guard_clamped) : null;
      var isSafe = safeByAi !== null ? safeByAi : (it.recommendation === 'safe_clean');
      if (isSafe && isAgentSelectable(it)) {
        agentsState.selectedIds[it.node_id] = true;
      }
    }
    renderAgents();
  }

  function clearAgentSelection() {
    agentsState.selectedIds = {};
    renderAgents();
  }

  function renderAgents() {
    if (!dom || !dom.agentsTableBody) { return; }
    syncAgentsProjectToggle();
    renderAgentsAiBar();
    ui.clear(dom.agentsTotals);
    ui.clear(dom.agentsTableBody);
    ui.clear(dom.agentsEmpty);

    if (agentsState.running) {
      dom.agentsTableWrap.hidden = true;
      dom.agentsActions.hidden = true;
      updateAgentsActionBar([]);
      dom.agentsEmpty.appendChild(ui.emptyState({
        icon: 'icon-search',
        i18n: 'explorer.agents.scanning'
      }));
      return;
    }

    if (agentsState.error) {
      dom.agentsTableWrap.hidden = true;
      dom.agentsActions.hidden = true;
      updateAgentsActionBar([]);
      dom.agentsEmpty.appendChild(ui.emptyState({
        icon: 'icon-caution',
        text: errText(agentsState.error)
      }));
      return;
    }

    if (!agentsState.scanned) {
      dom.agentsTableWrap.hidden = true;
      dom.agentsActions.hidden = true;
      updateAgentsActionBar([]);
      dom.agentsEmpty.appendChild(ui.emptyState({
        icon: 'icon-search',
        i18n: 'explorer.agents.empty'
      }));
      return;
    }

    var effSafeBytes = 0;
    var effReviewBytes = 0;
    var effKeepCount = 0;
    for (var sIdx = 0; sIdx < agentsState.items.length; sIdx += 1) {
      var sItem = agentsState.items[sIdx];
      var sEff = effectiveAgentVerdict(sItem);
      if (sEff === 'safe_clean') {
        effSafeBytes += nz(sItem.size);
      } else if (sEff === 'review') {
        effReviewBytes += nz(sItem.size);
      } else {
        effKeepCount += 1;
      }
    }
    var hasAiVerdicts = Object.keys(agentsState.aiVerdicts || {}).length > 0;
    ui.append(dom.agentsTotals, [
      ui.stat({ value: i18n.fmtBytes(agentsState.totalBytes), i18n: 'explorer.agents.stat_total' }),
      ui.stat({
        value: i18n.fmtBytes(hasAiVerdicts ? effSafeBytes : agentsState.safeBytes),
        i18n: 'explorer.agents.stat_safe',
        tone: 'success'
      }),
      ui.stat({
        value: i18n.fmtBytes(hasAiVerdicts ? effReviewBytes : agentsState.reviewBytes),
        i18n: 'explorer.agents.stat_review',
        tone: 'warn'
      }),
      ui.stat({
        value: i18n.fmtInt(hasAiVerdicts ? Math.max(agentsState.activeCount, effKeepCount) : agentsState.activeCount),
        i18n: 'explorer.agents.stat_active',
        tone: 'info'
      })
    ]);

    var list = filteredAgentItems();
    syncAgentSelection(list);
    if (!list.length) {
      dom.agentsTableWrap.hidden = true;
      dom.agentsActions.hidden = true;
      updateAgentsActionBar(list);
      dom.agentsEmpty.appendChild(ui.emptyState({
        icon: 'icon-disk',
        i18n: 'explorer.agents.empty'
      }));
      return;
    }

    dom.agentsActions.hidden = false;
    dom.agentsTableWrap.hidden = false;
    updateAgentsActionBar(list);

    var frag = document.createDocumentFragment();
    for (var i = 0; i < list.length; i += 1) {
      var it = list[i];
      var nid = it.node_id;
      var blocked = !isAgentSelectable(it);
      var chk = ui.el('input', {
        type: 'checkbox',
        checked: !blocked && !!agentsState.selectedIds[nid],
        disabled: blocked,
        on: {
          change: (function (id) {
            return function (ev) {
              if (ev.target.checked) { agentsState.selectedIds[id] = true; }
              else { delete agentsState.selectedIds[id]; }
              updateAgentsActionBar();
            };
          })(nid)
        }
      });

      var headTags = [
        ui.el('span', { class: 'dx__badge', text: it.agent_label || it.agent }),
        ui.el('span', { class: 'dx__name', text: it.name })
      ];
      if (it.is_active) {
        headTags.push(ui.tag({ tone: 'info', icon: 'icon-lock', i18n: 'explorer.agents.badge_active' }));
      }
      if (it.is_protected) {
        headTags.push(ui.tag({ tone: 'warn', icon: 'icon-shield', i18n: 'explorer.agents.badge_protected' }));
      }
      if (it.workspace_exists === false) {
        headTags.push(ui.tag({ tone: 'warn', icon: 'icon-caution', i18n: 'explorer.agents.badge_orphan' }));
      }

      var prof = it.profile || {};
      var bloatPct = Math.round(nz(prof.bloat_ratio) * 100);
      var knowPct = Math.round(nz(prof.knowledge_ratio) * 100);
      var barFill = ui.el('div', { class: 'dx__agent-bar-fill' });
      barFill.style.width = Math.max(0, Math.min(100, bloatPct)) + '%';

      var verdictTone = it.recommendation === 'safe_clean'
        ? 'success'
        : (it.recommendation === 'review' ? 'warn' : 'info');
      var verdictIcon = it.recommendation === 'safe_clean'
        ? 'icon-safe'
        : (it.recommendation === 'review' ? 'icon-caution' : 'icon-lock');
      var verdictKey = it.recommendation === 'safe_clean'
        ? 'explorer.agents.verdict_safe'
        : (it.recommendation === 'review' ? 'explorer.agents.verdict_review' : 'explorer.agents.verdict_keep');

      var ai = agentsState.aiVerdicts[nid] || null;
      var verdictTags = [
        ui.tag({
          tone: verdictTone,
          icon: verdictIcon,
          text: i18n.t(verdictKey, { score: i18n.fmtInt(nz(it.score)) })
        })
      ];
      if (ai) {
        var aiTone = ai.verdict === 'safe_clean'
          ? 'success'
          : (ai.verdict === 'review' ? 'warn' : 'info');
        var aiIcon = ai.verdict === 'safe_clean'
          ? 'icon-safe'
          : (ai.verdict === 'review' ? 'icon-caution' : 'icon-lock');
        var aiKey = ai.verdict === 'safe_clean'
          ? 'explorer.agents.ai_verdict_safe'
          : (ai.verdict === 'review' ? 'explorer.agents.ai_verdict_review' : 'explorer.agents.ai_verdict_keep');
        verdictTags.push(ui.tag({
          tone: aiTone,
          icon: aiIcon,
          text: i18n.t(aiKey, { conf: i18n.fmtInt(nz(ai.confidence)) })
        }));
        if (ai.guard_clamped) {
          verdictTags.push(ui.tag({
            tone: 'warn',
            icon: 'icon-shield',
            i18n: 'explorer.agents.ai_clamped'
          }));
        }
      }

      var artifactBody = [
        ui.el('div', { class: 'dx__agent-head' }, headTags),
        ui.el('span', { class: 'dx__vol-meta mono', text: it.path })
      ];
      if (ai) {
        var aiSum = i18n.pickField(ai, 'summary') || '';
        var aiPred = i18n.pickField(ai, 'prediction') || '';
        var aiAct = i18n.pickField(ai, 'action') || '';
        var noteLine = aiSum && aiPred ? (aiSum + ' — ' + aiPred) : (aiSum || aiPred);
        if (aiAct) {
          noteLine = noteLine ? (noteLine + ' [' + aiAct + ']') : aiAct;
        }
        if (noteLine) {
          artifactBody.push(ui.el('div', { class: 'dx__agent-ai-note', text: noteLine }));
        }
        var hl = ai.evidence_highlights || [];
        if (hl.length) {
          var chipNodes = [];
          for (var hIdx = 0; hIdx < hl.length && hIdx < 4; hIdx += 1) {
            chipNodes.push(ui.el('span', { class: 'dx__badge', text: String(hl[hIdx]) }));
          }
          artifactBody.push(ui.el('div', { class: 'dx__agent-ai-chips' }, chipNodes));
        }
        if (ai.guard_clamped) {
          var gNote = i18n.pickField(ai, 'guard_note') || '';
          if (gNote) {
            artifactBody.push(ui.el('div', { class: 'dx__agent-ai-guard', text: gNote }));
          }
        }
      }

      var reasonText = ai
        ? (i18n.pickField(ai, 'action') || i18n.pickField(it, 'reason') || '')
        : (i18n.pickField(it, 'reason') || '');
      var tr = ui.el('tr', {
        class: 'dx__tr',
        attrs: reasonText ? { title: reasonText } : null
      }, [
        ui.el('td', { class: 'dx__td' }, [chk]),
        ui.el('td', { class: 'dx__td dx__td--name' }, [
          ui.el('div', { class: 'dx__vol-body' }, artifactBody)
        ]),
        ui.el('td', { class: 'dx__td' }, [
          ui.el('div', { class: 'dx__agent-comp' }, [
            ui.el('div', { class: 'dx__agent-bar' }, [barFill]),
            ui.el('span', {
              class: 'dx__agent-comp-text num',
              text: i18n.t('explorer.agents.comp_label', {
                bloat: i18n.fmtInt(bloatPct),
                know: i18n.fmtInt(knowPct)
              })
            })
          ])
        ]),
        ui.el('td', { class: 'dx__td' }, [
          ui.el('div', { class: 'dx__agent-verdicts' }, verdictTags)
        ]),
        ui.el('td', { class: 'dx__td num', text: i18n.fmtBytes(it.size) }),
        ui.el('td', { class: 'dx__td num', text: i18n.fmtDate(it.mtime) }),
        ui.el('td', { class: 'dx__td dx__td--act' }, [
          ui.el('div', { class: 'dx__agent-row-acts' }, [
            ui.btn({
              icon: 'icon-soon',
              label: 'explorer.agents.row_ai',
              variant: 'ghost',
              size: 'sm',
              disabled: !agentsState.advisorBackend || agentsState.aiRunning ||
                agentsState.running || agentsState.cleaning,
              on: { click: (function (id) { return function () { adviseAgents(id); }; })(nid) }
            }),
            ui.btn({
              icon: 'icon-explorer',
              label: 'explorer.row.reveal',
              variant: 'ghost',
              size: 'sm',
              on: { click: (function (id) { return function () { reveal(id); }; })(nid) }
            })
          ])
        ])
      ]);
      frag.appendChild(tr);
    }
    dom.agentsTableBody.appendChild(frag);
    i18n.apply(dom.agentsWrap);
  }

  function cleanSelectedAgents() {
    if (agentsState.running || agentsState.cleaning || agentsState.aiRunning) { return; }
    var list = filteredAgentItems();
    syncAgentSelection(list);
    var ids = [];
    var aiSafeCnt = 0;
    var aiReviewCnt = 0;
    var unverifiedCnt = 0;
    for (var i = 0; i < list.length; i += 1) {
      var it = list[i];
      if (agentsState.selectedIds[it.node_id] && isAgentSelectable(it)) {
        ids.push(it.node_id);
        var aiV = agentsState.aiVerdicts[it.node_id];
        if (!aiV) { unverifiedCnt += 1; }
        else if (aiV.verdict === 'safe_clean') { aiSafeCnt += 1; }
        else { aiReviewCnt += 1; }
      }
    }
    if (!ids.length) {
      updateAgentsActionBar(list);
      return;
    }

    var cleanSeq = agentsSeq;
    agentsState.cleaning = true;
    updateAgentsActionBar(list);

    var chosenMode = agentsState.deleteMode === 'auto' ? 'auto' : 'hard';
    api.agentCleanPlan(ids, chosenMode).then(function (plan) {
      if (cleanSeq !== agentsSeq || agentsState.running) {
        agentsState.cleaning = false;
        updateAgentsActionBar();
        return;
      }
      if (!plan || !plan.runnable_count) {
        agentsState.cleaning = false;
        updateAgentsActionBar();
        ui.toast(i18n.t('explorer.agents.nothing_runnable'), { kind: 'warn' });
        return;
      }
      var lines = [
        i18n.t('explorer.agents.confirm_count', { count: i18n.fmtInt(plan.runnable_count) }),
        i18n.t('explorer.agents.confirm_size', { size: i18n.fmtBytes(plan.est_total) }),
        i18n.t('explorer.agents.confirm_ai_summary', {
          safe: i18n.fmtInt(aiSafeCnt),
          review: i18n.fmtInt(aiReviewCnt),
          unchecked: i18n.fmtInt(unverifiedCnt)
        })
      ];
      if (plan.skipped_count > 0) {
        lines.push(i18n.t('explorer.agents.confirm_skipped', {
          count: i18n.fmtInt(plan.skipped_count)
        }));
      }
      var noteText = plan.has_hard_delete
        ? i18n.t('explorer.agents.confirm_hard')
        : i18n.t('explorer.agents.confirm_recycle');

      ui.confirm({
        danger: plan.has_hard_delete === true,
        i18n: 'explorer.agents.confirm_title',
        body: 'explorer.agents.confirm_body',
        lines: lines,
        note: noteText,
        confirmKey: 'action.confirm'
      }).then(function (ok) {
        if (!ok || cleanSeq !== agentsSeq || agentsState.running) {
          agentsState.cleaning = false;
          updateAgentsActionBar();
          return;
        }
        api.agentCleanExecute(plan.token).then(function (out) {
          agentsState.cleaning = false;
          ui.toast(i18n.t('explorer.agents.cleaned_ok', {
            count: i18n.fmtInt((out && out.deleted_items) || 0),
            freed: i18n.fmtBytes((out && out.reclaimed_bytes) || 0)
          }), { kind: 'success' });
          loadVolumes(true);
          scanAgents();
        }, function (err) {
          agentsState.cleaning = false;
          updateAgentsActionBar();
          ui.showError(err);
        });
      });
    }, function (err) {
      agentsState.cleaning = false;
      updateAgentsActionBar();
      ui.showError(err);
    });
  }

  /* --- Real-Time Bloat & Space Culprits Diagnosis ----------------------------- */

  function culpritCategoryTag(cat) {
    if (cat === 'ai_agent') {
      return ui.tag({ tone: 'info', icon: 'icon-soon', i18n: 'explorer.culprits.cat_ai' });
    }
    if (cat === 'dev_cache') {
      return ui.tag({ tone: 'success', icon: 'icon-safe', i18n: 'explorer.culprits.cat_dev' });
    }
    if (cat === 'docker_wsl') {
      return ui.tag({ tone: 'warn', icon: 'icon-caution', i18n: 'explorer.culprits.cat_docker' });
    }
    if (cat === 'system') {
      return ui.tag({ tone: 'warn', icon: 'icon-shield', i18n: 'explorer.culprits.cat_system' });
    }
    return ui.tag({ tone: 'info', icon: 'icon-disk', i18n: 'explorer.culprits.cat_app' });
  }

  function formatAgeMinutes(mins) {
    var m = Math.max(0, Math.round(nz(mins)));
    if (m < 90) {
      return i18n.t('explorer.culprits.age_min', { n: i18n.fmtInt(m) });
    }
    return i18n.t('explorer.culprits.age_hr', { n: i18n.fmtInt(Math.round(m / 60)) });
  }

  function scanCulprits(vol) {
    if (!api || typeof api.diskCulprits !== 'function') { return; }
    var targetVol = vol || currentVolume();
    selectedVol = targetVol;
    var seq = ++culpritsSeq;
    culpritsState.running = true;
    culpritsState.scannedVol = targetVol;
    culpritsState.error = null;
    if (dom && dom.culpBtn) { dom.culpBtn.disabled = true; }
    renderCulprits();

    api.diskCulprits(targetVol, culpritsState.recentHours).then(function (res) {
      if (seq !== culpritsSeq) { return; }
      culpritsState.running = false;
      culpritsState.report = res || null;
      culpritsState.error = null;
      if (dom && dom.culpBtn) { dom.culpBtn.disabled = false; }
      renderCulprits();
    }, function (err) {
      if (seq !== culpritsSeq) { return; }
      culpritsState.running = false;
      culpritsState.error = err;
      if (dom && dom.culpBtn) { dom.culpBtn.disabled = false; }
      renderCulprits();
    });
  }

  function renderCulprits() {
    if (!dom || !dom.culpWrap) { return; }
    ui.clear(dom.culpTotals);
    ui.clear(dom.culpHogsBody);
    ui.clear(dom.culpRecentBody);
    ui.clear(dom.culpEmpty);

    if (culpritsState.running) {
      dom.culpHogsSec.hidden = true;
      dom.culpRecentSec.hidden = true;
      dom.culpEmpty.appendChild(ui.emptyState({
        icon: 'icon-search',
        i18n: 'explorer.culprits.scanning'
      }));
      return;
    }

    if (culpritsState.error) {
      dom.culpHogsSec.hidden = true;
      dom.culpRecentSec.hidden = true;
      dom.culpEmpty.appendChild(ui.emptyState({
        icon: 'icon-caution',
        text: errText(culpritsState.error)
      }));
      return;
    }

    var rep = culpritsState.report;
    if (!rep) {
      dom.culpHogsSec.hidden = true;
      dom.culpRecentSec.hidden = true;
      dom.culpEmpty.appendChild(ui.emptyState({
        icon: 'icon-disk',
        i18n: 'explorer.culprits.empty'
      }));
      return;
    }

    var hogs = rep.top_hogs || [];
    var recent = rep.recent_growth || [];
    var volLbl = rep.volume || currentVolume();
    ui.append(dom.culpTotals, [
      ui.stat({
        value: i18n.fmtBytes(nz(rep.used_bytes)),
        text: i18n.t('explorer.culprits.stat_used', { vol: volLbl })
      }),
      ui.stat({
        value: i18n.fmtBytes(nz(rep.free_bytes)),
        text: i18n.t('explorer.culprits.stat_free', { pct: i18n.fmtPct(nz(rep.free_pct)) }),
        tone: nz(rep.free_pct) < 10 ? 'danger' : 'success'
      }),
      ui.stat({
        value: i18n.fmtInt(hogs.length),
        i18n: 'explorer.culprits.stat_hogs',
        tone: 'warn'
      }),
      ui.stat({
        value: i18n.fmtInt(recent.length),
        i18n: 'explorer.culprits.stat_recent',
        tone: 'info'
      })
    ]);

    dom.culpHogsHead.textContent = i18n.t('explorer.culprits.hogs_title', { vol: volLbl });
    dom.culpRecentHead.textContent = i18n.t('explorer.culprits.recent_title', {
      hours: i18n.fmtInt(nz(rep.recent_hours) || culpritsState.recentHours)
    });

    dom.culpHogsSec.hidden = !hogs.length;
    var hogFrag = document.createDocumentFragment();
    for (var i = 0; i < hogs.length; i += 1) {
      var h = hogs[i];
      var hNid = h.node_id;
      var hint = i18n.pickField(h, 'hint') || '';
      var acts = [];
      if (h.action_route === 'agents') {
        acts.push(ui.btn({
          icon: 'icon-soon',
          i18n: 'explorer.culprits.go_agents',
          variant: 'ghost',
          size: 'sm',
          on: { click: function () { switchTab('agents'); } }
        }));
      } else if (h.action_route === 'clean') {
        acts.push(ui.btn({
          icon: 'icon-clean',
          i18n: 'explorer.culprits.go_clean',
          variant: 'ghost',
          size: 'sm',
          on: { click: function () { if (app() && app().go) { app().go('clean'); } } }
        }));
      }
      acts.push(ui.btn({
        icon: 'icon-explorer',
        label: 'explorer.row.reveal',
        variant: 'ghost',
        size: 'sm',
        on: { click: (function (id) { return function () { reveal(id); }; })(hNid) }
      }));
      hogFrag.appendChild(ui.el('tr', { class: 'dx__tr' }, [
        ui.el('td', { class: 'dx__td dx__td--name' }, [
          ui.el('div', { class: 'dx__vol-body' }, [
            ui.el('span', { class: 'dx__name', text: String(h.name || '') }),
            ui.el('span', { class: 'dx__vol-meta mono', text: String(h.path || '') }),
            hint ? ui.el('span', { class: 'dx__culp-hint', text: hint }) : null
          ])
        ]),
        ui.el('td', { class: 'dx__td' }, [culpritCategoryTag(h.category)]),
        ui.el('td', {
          class: 'dx__td num',
          text: i18n.fmtBytes(nz(h.size), { truncated: h.truncated === true })
        }),
        ui.el('td', { class: 'dx__td dx__td--act' }, [
          ui.el('div', { class: 'dx__agent-row-acts' }, acts)
        ])
      ]));
    }
    dom.culpHogsBody.appendChild(hogFrag);

    dom.culpRecentSec.hidden = false;
    dom.culpRecentTableWrap.hidden = !recent.length;
    dom.culpRecentNone.hidden = !!recent.length;
    if (recent.length) {
      var recFrag = document.createDocumentFragment();
      for (var r = 0; r < recent.length; r += 1) {
        var rf = recent[r];
        var rNid = rf.node_id;
        recFrag.appendChild(ui.el('tr', { class: 'dx__tr' }, [
          ui.el('td', { class: 'dx__td dx__td--name' }, [
            ui.el('div', { class: 'dx__vol-body' }, [
              ui.el('span', { class: 'dx__name', text: String(rf.name || '') }),
              ui.el('span', { class: 'dx__vol-meta mono', text: String(rf.path || '') })
            ])
          ]),
          ui.el('td', { class: 'dx__td' }, [culpritCategoryTag(rf.category)]),
          ui.el('td', { class: 'dx__td num', text: i18n.fmtBytes(nz(rf.size)) }),
          ui.el('td', { class: 'dx__td num', text: formatAgeMinutes(rf.age_minutes) }),
          ui.el('td', { class: 'dx__td dx__td--act' }, [
            ui.btn({
              icon: 'icon-explorer',
              label: 'explorer.row.reveal',
              variant: 'ghost',
              size: 'sm',
              on: { click: (function (id) { return function () { reveal(id); }; })(rNid) }
            })
          ])
        ]));
      }
      dom.culpRecentBody.appendChild(recFrag);
    }
    i18n.apply(dom.culpWrap);
  }

  /* --- Sub-mode Tab Switcher -------------------------------------------------- */

  function switchTab(tab) {
    activeTab = tab;
    if (!dom) { return; }
    dom.tabTree.classList.toggle('is-active', tab === 'tree');
    dom.tabTree.setAttribute('aria-selected', tab === 'tree' ? 'true' : 'false');
    dom.tabLarge.classList.toggle('is-active', tab === 'large');
    dom.tabLarge.setAttribute('aria-selected', tab === 'large' ? 'true' : 'false');
    dom.tabDupes.classList.toggle('is-active', tab === 'dupes');
    dom.tabDupes.setAttribute('aria-selected', tab === 'dupes' ? 'true' : 'false');
    dom.tabAgents.classList.toggle('is-active', tab === 'agents');
    dom.tabAgents.setAttribute('aria-selected', tab === 'agents' ? 'true' : 'false');
    dom.tabCulprits.classList.toggle('is-active', tab === 'culprits');
    dom.tabCulprits.setAttribute('aria-selected', tab === 'culprits' ? 'true' : 'false');

    var isTree = tab === 'tree';
    var isLarge = tab === 'large';
    var isDupes = tab === 'dupes';
    var isAgents = tab === 'agents';
    var isCulprits = tab === 'culprits';

    dom.crumbs.hidden = !isTree;
    dom.path.hidden = !isTree;
    dom.progress.hidden = !isTree || !running;
    dom.body.hidden = !isTree || !head;
    dom.empty.hidden = !isTree || !!head;

    dom.largeWrap.hidden = !isLarge;
    dom.dupesWrap.hidden = !isDupes;
    dom.agentsWrap.hidden = !isAgents;
    dom.culpWrap.hidden = !isCulprits;
    renderVols();
    syncAgentsProjectToggle();

    var vol = currentVolume();
    if (isLarge) {
      if (!largeState.scannedVol) {
        scanLargeFiles(vol);
      } else {
        renderLargeFiles();
      }
    } else if (isDupes) {
      if (!dupesState.scannedVol) {
        scanDuplicates(vol);
      } else {
        renderDuplicates();
      }
    } else if (isAgents) {
      if (!agentsState.aiRunning) {
        loadAgentAdvisorStatus(false);
      }
      if (!agentsState.scanned && !agentsState.running && !agentsState.error) {
        scanAgents();
      } else {
        renderAgents();
      }
    } else if (isCulprits) {
      if (!culpritsState.scannedVol && !culpritsState.running) {
        scanCulprits(vol);
      } else {
        renderCulprits();
      }
    }
  }

  /* --- lifecycle -------------------------------------------------------------- */

  function reloadLevel() {
    if (head && head.node_id) { openNode(head.node_id); }
  }

  function revealCurrent() {
    if (head && head.node_id) { reveal(head.node_id); }
  }

  function mount(host) {
    var pick = ui.card({ icon: 'icon-disk', i18n: 'explorer.pick' });
    var volsBox = ui.el('div', { class: 'dx__vols' });
    pick.body.appendChild(volsBox);

    var stop = ui.btn({
      icon: 'icon-stop', i18n: 'explorer.stop', variant: 'danger', size: 'sm',
      on: { click: stopWalk }
    });
    stop.hidden = true;
    var reload = ui.btn({
      icon: 'icon-refresh', label: 'explorer.reload', variant: 'ghost', size: 'sm',
      disabled: true, on: { click: reloadLevel }
    });
    var revealHere = ui.btn({
      icon: 'icon-explorer', label: 'explorer.reveal', variant: 'ghost', size: 'sm',
      disabled: true, on: { click: revealCurrent }
    });
    var panel = ui.card({
      icon: 'icon-explorer', i18n: 'explorer.level',
      actions: [reload, revealHere, stop]
    });

    var tabTree = ui.el('button', {
      class: 'dx__tab is-active',
      type: 'button',
      role: 'tab',
      i18n: 'explorer.tab.tree',
      on: { click: function () { switchTab('tree'); } }
    });
    var tabLarge = ui.el('button', {
      class: 'dx__tab',
      type: 'button',
      role: 'tab',
      i18n: 'explorer.tab.large',
      on: { click: function () { switchTab('large'); } }
    });
    var tabDupes = ui.el('button', {
      class: 'dx__tab',
      type: 'button',
      role: 'tab',
      i18n: 'explorer.tab.dupes',
      on: { click: function () { switchTab('dupes'); } }
    });
    var tabAgents = ui.el('button', {
      class: 'dx__tab',
      type: 'button',
      role: 'tab',
      i18n: 'explorer.tab.agents',
      on: { click: function () { switchTab('agents'); } }
    });
    var tabCulprits = ui.el('button', {
      class: 'dx__tab',
      type: 'button',
      role: 'tab',
      i18n: 'explorer.tab.culprits',
      on: { click: function () { switchTab('culprits'); } }
    });
    var tabs = ui.el('div', { class: 'dx__tabs', role: 'tablist' }, [
      tabTree, tabLarge, tabDupes, tabAgents, tabCulprits
    ]);

    var crumbs = ui.el('nav', {
      class: 'dx__crumbs', i18nAttr: 'aria-label:explorer.crumbs'
    });
    var path = ui.el('p', { class: 'dx__path mono' });
    var progress = ui.progress();
    progress.hidden = true;

    var totals = ui.el('div', { class: 'dx__totals' });
    var map = ui.el('div', { class: 'dx__map' });
    var filter = ui.el('input', {
      type: 'search',
      class: 'dx__filter',
      i18nAttr: 'placeholder:explorer.filter.hint',
      on: {
        input: function (ev) {
          filterText = ev.target.value;
          renderTable();
        }
      }
    });
    var count = ui.el('p', { class: 'dx__count num' });
    var tools = ui.el('div', { class: 'dx__tools' }, [
      ui.field({ i18n: 'explorer.filter', control: filter, id: 'dx-filter' }),
      count
    ]);

    var thead = ui.el('thead', null, null);
    var tbody = ui.el('tbody', null, null);
    /* A real table with a caption and column headers, because this is tabular data and
       a screen reader should be told so -- and because it is the map's equivalent. */
    var tableWrap = ui.el('div', { class: 'dx__table-wrap' }, [
      ui.el('table', { class: 'dx__table' }, [
        ui.el('caption', { class: 'dx__caption', i18n: 'explorer.table' }),
        thead,
        tbody
      ])
    ]);
    tableWrap.hidden = true;
    var tableEmpty = ui.el('div', { class: 'dx__table-empty' });
    var notes = ui.el('div', { class: 'dx__notes' });

    var body = ui.el('div', { class: 'dx__body' }, [
      totals, map, tools, tableWrap, tableEmpty, notes
    ]);
    body.hidden = true;
    var empty = ui.emptyState({
      icon: 'icon-explorer', i18n: 'explorer.empty'
    });

    /* Large Files Wrap */
    var largeMinSelect = ui.el('select', {
      class: 'dx__sub-select',
      on: {
        change: function (ev) {
          largeState.minMb = parseInt(ev.target.value, 10) || 100;
          scanLargeFiles();
        }
      }
    }, [
      ui.el('option', { value: '100', text: '≥ 100 MB' }),
      ui.el('option', { value: '500', text: '≥ 500 MB' }),
      ui.el('option', { value: '1024', text: '≥ 1 GB' }),
      ui.el('option', { value: '2048', text: '≥ 2 GB' }),
      ui.el('option', { value: '5120', text: '≥ 5 GB' })
    ]);

    var largeCatSelect = ui.el('select', {
      class: 'dx__sub-select',
      on: {
        change: function (ev) {
          largeState.cat = ev.target.value;
          renderLargeFiles();
        }
      }
    }, [
      ui.el('option', { value: 'all', i18n: 'explorer.large.cat_all' }),
      ui.el('option', { value: 'media', i18n: 'explorer.large.cat_media' }),
      ui.el('option', { value: 'archive', i18n: 'explorer.large.cat_archive' }),
      ui.el('option', { value: 'installer', i18n: 'explorer.large.cat_installer' }),
      ui.el('option', { value: 'document', i18n: 'explorer.large.cat_document' }),
      ui.el('option', { value: 'other', i18n: 'explorer.large.cat_other' })
    ]);

    var largeBtn = ui.btn({
      icon: 'icon-search',
      i18n: 'explorer.large.scan',
      variant: 'primary',
      size: 'sm',
      on: { click: function () { scanLargeFiles(); } }
    });

    var largeBar = ui.el('div', { class: 'dx__sub-bar' }, [
      ui.el('div', { class: 'dx__sub-tools' }, [
        ui.el('span', { i18n: 'explorer.large.min_size' }),
        largeMinSelect,
        ui.el('span', { i18n: 'explorer.large.cat' }),
        largeCatSelect
      ]),
      largeBtn
    ]);

    var largeSummary = ui.el('div', { class: 'dx__sub-summary num' });

    var largeThead = ui.el('thead', null, [
      ui.el('tr', { class: 'dx__tr' }, [
        ui.el('th', { class: 'dx__th', i18n: 'explorer.large.col_file' }),
        ui.el('th', { class: 'dx__th', i18n: 'explorer.large.col_cat' }),
        ui.el('th', { class: 'dx__th dx__th--num', i18n: 'explorer.large.col_size' }),
        ui.el('th', { class: 'dx__th dx__th--num', i18n: 'explorer.large.col_mtime' }),
        ui.el('th', { class: 'dx__th', i18n: 'explorer.large.col_actions' })
      ])
    ]);
    var largeTbody = ui.el('tbody', null, null);
    var largeTableWrap = ui.el('div', { class: 'dx__table-wrap' }, [
      ui.el('table', { class: 'dx__table' }, [
        ui.el('caption', { class: 'dx__caption', i18n: 'explorer.tab.large' }),
        largeThead,
        largeTbody
      ])
    ]);
    largeTableWrap.hidden = true;
    var largeTableEmpty = ui.el('div', { class: 'dx__table-empty' });

    var largeWrap = ui.el('div', { class: 'dx__sub-body' }, [
      largeBar,
      largeSummary,
      largeTableWrap,
      largeTableEmpty
    ]);
    largeWrap.hidden = true;

    /* Duplicates Wrap */
    var dupesMinSelect = ui.el('select', {
      class: 'dx__sub-select',
      on: {
        change: function (ev) {
          dupesState.minKb = parseInt(ev.target.value, 10) || 1024;
          scanDuplicates();
        }
      }
    }, [
      ui.el('option', { value: '1024', text: '≥ 1 MB' }),
      ui.el('option', { value: '10240', text: '≥ 10 MB' }),
      ui.el('option', { value: '51200', text: '≥ 50 MB' }),
      ui.el('option', { value: '102400', text: '≥ 100 MB' }),
      ui.el('option', { value: '512000', text: '≥ 500 MB' })
    ]);

    var dupesBtn = ui.btn({
      icon: 'icon-search',
      i18n: 'explorer.dupes.scan',
      variant: 'primary',
      size: 'sm',
      on: { click: function () { scanDuplicates(); } }
    });

    var dupesBar = ui.el('div', { class: 'dx__sub-bar' }, [
      ui.el('div', { class: 'dx__sub-tools' }, [
        ui.el('span', { i18n: 'explorer.dupes.min_size' }),
        dupesMinSelect
      ]),
      dupesBtn
    ]);

    var dupesSummary = ui.el('div', { class: 'dx__sub-summary num' });
    var dupesDeleteBtn = ui.btn({
      icon: 'icon-clean',
      text: i18n.t('explorer.dupes.delete_btn', { count: '0' }),
      variant: 'danger',
      size: 'sm',
      disabled: true,
      on: { click: deleteSelectedDupes }
    });
    var dupesDeleteLabel = dupesDeleteBtn.querySelector('span');
    var dupesActions = ui.el('div', { class: 'dx__dupe-actions' }, [
      dupesSummary,
      dupesDeleteBtn
    ]);
    dupesActions.hidden = true;

    var dupesList = ui.el('div', { class: 'dx__sub-body' });
    var dupesEmpty = ui.el('div', { class: 'dx__table-empty' });

    var dupesWrap = ui.el('div', { class: 'dx__sub-body' }, [
      dupesBar,
      dupesActions,
      dupesList,
      dupesEmpty
    ]);
    dupesWrap.hidden = true;

    /* AI Agent Brain & Artifact Analyzer Wrap */
    var agentsRecSelect = ui.el('select', {
      class: 'dx__sub-select',
      on: {
        change: function (ev) {
          agentsState.recFilter = ev.target.value;
          renderAgents();
        }
      }
    }, [
      ui.el('option', { value: 'all', i18n: 'explorer.agents.rec_all' }),
      ui.el('option', { value: 'safe_clean', i18n: 'explorer.agents.rec_safe' }),
      ui.el('option', { value: 'review', i18n: 'explorer.agents.rec_review' }),
      ui.el('option', { value: 'keep', i18n: 'explorer.agents.rec_keep' })
    ]);

    var agentsAgentSelect = ui.el('select', {
      class: 'dx__sub-select',
      on: {
        change: function (ev) {
          agentsState.agentFilter = ev.target.value;
          renderAgents();
        }
      }
    }, [
      ui.el('option', { value: 'all', i18n: 'explorer.agents.agent_all' })
    ]);

    var agentsSearchInput = ui.el('input', {
      type: 'search',
      class: 'dx__agent-search',
      i18nAttr: 'placeholder:explorer.agents.search_hint',
      on: {
        input: function (ev) {
          agentsState.searchText = ev.target.value;
          var curList = filteredAgentItems();
          syncAgentSelection(curList);
          updateAgentsActionBar(curList);
          if (agentsSearchTimer !== null) {
            window.clearTimeout(agentsSearchTimer);
          }
          agentsSearchTimer = window.setTimeout(function () {
            agentsSearchTimer = null;
            renderAgents();
          }, 120);
        }
      }
    });

    var agentsProjChk = ui.el('input', {
      type: 'checkbox',
      checked: agentsState.includeProjects,
      on: {
        change: function (ev) {
          if (agentsState.volFilter !== 'all') {
            syncAgentsProjectToggle();
            return;
          }
          agentsState.includeProjects = !!ev.target.checked;
          if (agentsState.scanned || agentsState.running || agentsState.error) {
            scanAgents();
          }
        }
      }
    });
    var agentsProjLabel = ui.el('label', { class: 'dx__agent-check-label' }, [
      agentsProjChk,
      ui.el('span', { i18n: 'explorer.agents.include_projects' })
    ]);

    var agentsScanBtn = ui.btn({
      icon: 'icon-search',
      i18n: 'explorer.agents.scan',
      variant: 'primary',
      size: 'sm',
      on: { click: scanAgents }
    });

    var agentsVolSelect = ui.el('select', {
      class: 'dx__sub-select',
      on: {
        change: function (ev) {
          agentsState.volFilter = ev.target.value;
          syncAgentsProjectToggle();
          renderVols();
          scanAgents();
        }
      }
    }, [
      ui.el('option', { value: 'all', i18n: 'explorer.agents.vol_all' })
    ]);

    var agentsAiSelect = ui.el('select', {
      class: 'dx__sub-select',
      disabled: true,
      on: {
        change: function (ev) {
          advisorStatusSeq += 1;
          agentsState.advisorBackend = ev.target.value || '';
          var savedMap = agentsState.advisorBackendModels || {};
          agentsState.advisorModel = savedMap[agentsState.advisorBackend] || '';
          rebuildAgentModelOptions();
          updateAgentsActionBar();
          if (agentsState.advisorBackend && api && typeof api.agentAdvisorConfigSet === 'function') {
            var setSeq = advisorStatusSeq;
            api.agentAdvisorConfigSet({ backend: agentsState.advisorBackend }).then(function (data) {
              if (setSeq !== advisorStatusSeq) { return; }
              if (data && data.config && data.config.backend_models) {
                agentsState.advisorBackendModels = data.config.backend_models;
              }
              if (data && data.backends) {
                agentsState.advisorBackends = data.backends;
                if (data.selected_backend) {
                  agentsState.advisorBackend = data.selected_backend;
                }
                rebuildAgentAdvisorOptions();
              }
            }, function () { /* ignore save error */ });
          }
        }
      }
    }, [
      ui.el('option', { value: '', i18n: 'explorer.agents.ai_none_installed' })
    ]);

    var agentsAiModelSelect = ui.el('select', {
      class: 'dx__sub-select',
      disabled: true,
      on: {
        change: function (ev) {
          var mdl = ev.target.value || '';
          var cur = agentsState.advisorBackend || '';
          agentsState.advisorModel = mdl;
          var nextMap = {};
          var oldMap = agentsState.advisorBackendModels || {};
          for (var k in oldMap) {
            if (Object.prototype.hasOwnProperty.call(oldMap, k) && oldMap[k]) {
              nextMap[k] = oldMap[k];
            }
          }
          if (cur) {
            if (mdl) { nextMap[cur] = mdl; }
            else { delete nextMap[cur]; }
          }
          agentsState.advisorBackendModels = nextMap;
          if (cur && api && typeof api.agentAdvisorConfigSet === 'function') {
            advisorStatusSeq += 1;
            var setSeq = advisorStatusSeq;
            api.agentAdvisorConfigSet({
              backend: cur,
              model: mdl,
              backend_models: nextMap
            }).then(function (data) {
              if (setSeq !== advisorStatusSeq) { return; }
              if (data && data.backends) {
                agentsState.advisorBackends = data.backends;
                rebuildAgentAdvisorOptions();
              }
            }, function () { /* ignore save error */ });
          }
        }
      }
    }, [
      ui.el('option', { value: '', i18n: 'explorer.agents.ai_model_auto' })
    ]);

    var agentsAiRefreshBtn = ui.btn({
      icon: 'icon-refresh',
      label: 'settings.ai.refresh',
      variant: 'ghost',
      size: 'sm',
      on: { click: function () { loadAgentAdvisorStatus(true); } }
    });

    var agentsAiBtn = ui.btn({
      icon: 'icon-soon',
      i18n: 'explorer.agents.ai_analyze',
      variant: 'ghost',
      size: 'sm',
      disabled: true,
      on: { click: function () { adviseAgents(null); } }
    });

    var agentsAutoCleanBtn = ui.btn({
      icon: 'icon-clean',
      i18n: 'explorer.agents.ai_auto_clean',
      variant: 'primary',
      size: 'sm',
      disabled: true,
      on: { click: autoCleanWithAgent }
    });

    var agentsBar = ui.el('div', { class: 'dx__sub-bar' }, [
      ui.el('div', { class: 'dx__sub-tools' }, [
        ui.el('span', { i18n: 'explorer.agents.filter_vol' }),
        agentsVolSelect,
        ui.el('span', { i18n: 'explorer.agents.filter_rec' }),
        agentsRecSelect,
        ui.el('span', { i18n: 'explorer.agents.filter_agent' }),
        agentsAgentSelect,
        agentsSearchInput,
        agentsProjLabel
      ]),
      agentsScanBtn
    ]);

    var agentsAiBar = ui.el('div', { class: 'dx__agent-ai-bar', hidden: true });
    var agentsTotals = ui.el('div', { class: 'dx__totals' });
    var agentsSummary = ui.el('div', { class: 'dx__sub-summary num' });
    var agentsSelectSafeBtn = ui.btn({
      icon: 'icon-safe',
      i18n: 'explorer.agents.select_safe',
      variant: 'ghost',
      size: 'sm',
      on: { click: selectSafeAgents }
    });
    var agentsSelectNoneBtn = ui.btn({
      i18n: 'explorer.agents.select_none',
      variant: 'ghost',
      size: 'sm',
      on: { click: clearAgentSelection }
    });
    var agentsDeleteModeSelect = ui.el('select', {
      class: 'dx__sub-select',
      on: {
        change: function (ev) {
          agentsState.deleteMode = ev.target.value === 'auto' ? 'auto' : 'hard';
        }
      }
    }, [
      ui.el('option', { value: 'hard', i18n: 'explorer.agents.mode_hard' }),
      ui.el('option', { value: 'auto', i18n: 'explorer.agents.mode_recycle' })
    ]);
    var agentsCleanBtn = ui.btn({
      icon: 'icon-clean',
      text: i18n.t('explorer.agents.clean_btn', { count: '0', size: i18n.fmtBytes(0) }),
      variant: 'danger',
      size: 'sm',
      disabled: true,
      on: { click: cleanSelectedAgents }
    });
    var agentsCleanLabel = agentsCleanBtn.querySelector('span');
    var agentsActions = ui.el('div', { class: 'dx__agent-actions' }, [
      agentsSummary,
      ui.el('div', { class: 'dx__agent-sel-btns' }, [
        ui.el('span', { class: 'dx__agent-ai-lbl', i18n: 'explorer.agents.ai_backend' }),
        agentsAiSelect,
        agentsAiModelSelect,
        agentsAiRefreshBtn,
        agentsAiBtn,
        agentsAutoCleanBtn,
        agentsSelectSafeBtn,
        agentsSelectNoneBtn,
        agentsDeleteModeSelect,
        agentsCleanBtn
      ])
    ]);
    agentsActions.hidden = true;

    var agentsThead = ui.el('thead', null, [
      ui.el('tr', { class: 'dx__tr' }, [
        ui.el('th', { class: 'dx__th', text: '' }),
        ui.el('th', { class: 'dx__th', i18n: 'explorer.agents.col_artifact' }),
        ui.el('th', { class: 'dx__th', i18n: 'explorer.agents.col_comp' }),
        ui.el('th', { class: 'dx__th', i18n: 'explorer.agents.col_verdict' }),
        ui.el('th', { class: 'dx__th dx__th--num', i18n: 'explorer.agents.col_size' }),
        ui.el('th', { class: 'dx__th dx__th--num', i18n: 'explorer.agents.col_mtime' }),
        ui.el('th', { class: 'dx__th', i18n: 'explorer.agents.col_actions' })
      ])
    ]);
    var agentsTbody = ui.el('tbody', null, null);
    var agentsTableWrap = ui.el('div', { class: 'dx__table-wrap' }, [
      ui.el('table', { class: 'dx__table' }, [
        ui.el('caption', { class: 'dx__caption', i18n: 'explorer.tab.agents' }),
        agentsThead,
        agentsTbody
      ])
    ]);
    agentsTableWrap.hidden = true;
    var agentsEmpty = ui.el('div', { class: 'dx__table-empty' });

    var agentsWrap = ui.el('div', { class: 'dx__sub-body' }, [
      agentsBar,
      agentsAiBar,
      agentsTotals,
      agentsActions,
      agentsTableWrap,
      agentsEmpty
    ]);
    agentsWrap.hidden = true;

    /* Real-Time Bloat & Space Culprits Wrap */
    var culpHoursSelect = ui.el('select', {
      class: 'dx__sub-select',
      on: {
        change: function (ev) {
          culpritsState.recentHours = parseInt(ev.target.value, 10) || 6;
          scanCulprits();
        }
      }
    }, [
      ui.el('option', { value: '6', i18n: 'explorer.culprits.hours_6' }),
      ui.el('option', { value: '24', i18n: 'explorer.culprits.hours_24' }),
      ui.el('option', { value: '72', i18n: 'explorer.culprits.hours_72' })
    ]);
    var culpBtn = ui.btn({
      icon: 'icon-search',
      i18n: 'explorer.culprits.scan',
      variant: 'primary',
      size: 'sm',
      on: { click: function () { scanCulprits(); } }
    });
    var culpBar = ui.el('div', { class: 'dx__sub-bar' }, [
      ui.el('div', { class: 'dx__sub-tools' }, [
        ui.el('span', { i18n: 'explorer.culprits.window' }),
        culpHoursSelect
      ]),
      culpBtn
    ]);
    var culpTotals = ui.el('div', { class: 'dx__totals' });

    var culpHogsHead = ui.el('h3', { class: 'dx__culp-head' });
    var culpHogsBody = ui.el('tbody', null, null);
    var culpHogsSec = ui.el('div', { class: 'dx__culp-section' }, [
      culpHogsHead,
      ui.el('div', { class: 'dx__table-wrap' }, [
        ui.el('table', { class: 'dx__table' }, [
          ui.el('caption', { class: 'dx__caption', i18n: 'explorer.tab.culprits' }),
          ui.el('thead', null, [
            ui.el('tr', { class: 'dx__tr' }, [
              ui.el('th', { class: 'dx__th', i18n: 'explorer.culprits.col_target' }),
              ui.el('th', { class: 'dx__th', i18n: 'explorer.culprits.col_cat' }),
              ui.el('th', { class: 'dx__th dx__th--num', i18n: 'explorer.culprits.col_size' }),
              ui.el('th', { class: 'dx__th', i18n: 'explorer.culprits.col_actions' })
            ])
          ]),
          culpHogsBody
        ])
      ])
    ]);
    culpHogsSec.hidden = true;

    var culpRecentHead = ui.el('h3', { class: 'dx__culp-head' });
    var culpRecentBody = ui.el('tbody', null, null);
    var culpRecentTableWrap = ui.el('div', { class: 'dx__table-wrap' }, [
      ui.el('table', { class: 'dx__table' }, [
        ui.el('caption', { class: 'dx__caption', i18n: 'explorer.tab.culprits' }),
        ui.el('thead', null, [
          ui.el('tr', { class: 'dx__tr' }, [
            ui.el('th', { class: 'dx__th', i18n: 'explorer.culprits.col_target' }),
            ui.el('th', { class: 'dx__th', i18n: 'explorer.culprits.col_cat' }),
            ui.el('th', { class: 'dx__th dx__th--num', i18n: 'explorer.culprits.col_size' }),
            ui.el('th', { class: 'dx__th dx__th--num', i18n: 'explorer.culprits.col_when' }),
            ui.el('th', { class: 'dx__th', i18n: 'explorer.culprits.col_actions' })
          ])
        ]),
        culpRecentBody
      ])
    ]);
    var culpRecentNone = ui.el('p', {
      class: 'dx__culp-hint',
      i18n: 'explorer.culprits.recent_none'
    });
    culpRecentNone.hidden = true;
    var culpRecentSec = ui.el('div', { class: 'dx__culp-section' }, [
      culpRecentHead,
      culpRecentTableWrap,
      culpRecentNone
    ]);
    culpRecentSec.hidden = true;

    var culpEmpty = ui.el('div', { class: 'dx__table-empty' });
    var culpWrap = ui.el('div', { class: 'dx__sub-body' }, [
      culpBar,
      culpTotals,
      culpHogsSec,
      culpRecentSec,
      culpEmpty
    ]);
    culpWrap.hidden = true;

    ui.append(panel.body, [
      tabs, crumbs, path, progress, body, empty, largeWrap, dupesWrap, agentsWrap, culpWrap
    ]);

    host.appendChild(pick);
    host.appendChild(panel);

    dom = {
      vols: volsBox,
      tabs: tabs,
      tabTree: tabTree,
      tabLarge: tabLarge,
      tabDupes: tabDupes,
      tabAgents: tabAgents,
      tabCulprits: tabCulprits,
      crumbs: crumbs,
      path: path,
      progress: progress,
      stop: stop,
      reload: reload,
      revealHere: revealHere,
      totals: totals,
      map: map,
      filter: filter,
      count: count,
      thead: thead,
      tbody: tbody,
      tableWrap: tableWrap,
      tableEmpty: tableEmpty,
      notes: notes,
      body: body,
      empty: empty,
      largeWrap: largeWrap,
      largeBtn: largeBtn,
      largeSummary: largeSummary,
      largeTableWrap: largeTableWrap,
      largeTableBody: largeTbody,
      largeTableEmpty: largeTableEmpty,
      dupesWrap: dupesWrap,
      dupesBtn: dupesBtn,
      dupesActions: dupesActions,
      dupesSummary: dupesSummary,
      dupesDeleteBtn: dupesDeleteBtn,
      dupesDeleteLabel: dupesDeleteLabel,
      dupesList: dupesList,
      dupesEmpty: dupesEmpty,
      agentsWrap: agentsWrap,
      agentsScanBtn: agentsScanBtn,
      agentsVolSelect: agentsVolSelect,
      agentsAgentSelect: agentsAgentSelect,
      agentsAiSelect: agentsAiSelect,
      agentsAiModelSelect: agentsAiModelSelect,
      agentsAiRefreshBtn: agentsAiRefreshBtn,
      agentsAiBtn: agentsAiBtn,
      agentsAutoCleanBtn: agentsAutoCleanBtn,
      agentsAiBar: agentsAiBar,
      agentsAiStatusSpan: null,
      agentsProjChk: agentsProjChk,
      agentsProjLabel: agentsProjLabel,
      agentsTotals: agentsTotals,
      agentsActions: agentsActions,
      agentsSummary: agentsSummary,
      agentsDeleteModeSelect: agentsDeleteModeSelect,
      agentsCleanBtn: agentsCleanBtn,
      agentsCleanLabel: agentsCleanLabel,
      agentsTableWrap: agentsTableWrap,
      agentsTableBody: agentsTbody,
      agentsEmpty: agentsEmpty,
      culpWrap: culpWrap,
      culpBtn: culpBtn,
      culpTotals: culpTotals,
      culpHogsSec: culpHogsSec,
      culpHogsHead: culpHogsHead,
      culpHogsBody: culpHogsBody,
      culpRecentSec: culpRecentSec,
      culpRecentHead: culpRecentHead,
      culpRecentTableWrap: culpRecentTableWrap,
      culpRecentBody: culpRecentBody,
      culpRecentNone: culpRecentNone,
      culpEmpty: culpEmpty
    };
    syncAgentsProjectToggle();
  }

  /*
   * Per visit. The drive list is refreshed because free space moves -- a clean may have
   * run since -- and a walk left running while the user was elsewhere is re-attached
   * rather than restarted: `jobId` outlives `watcher`, and that is the difference
   * between picking the polling back up and walking a million files twice.
   */
  function enter(host, actions) {
    if (actions) {
      actions.appendChild(ui.btn({
        icon: 'icon-refresh', label: 'explorer.refresh', variant: 'ghost',
        on: { click: function () { loadVolumes(true); } }
      }));
    }
    loadVolumes(true);
    if (activeTab === 'agents' && !agentsState.aiRunning) {
      loadAgentAdvisorStatus(false);
    }
    if (jobId && !watcher) { attach(jobId); }
    renderAll();
  }

  /* Stop polling, keep the job. Cancelling here would throw away a walk the user only
     navigated away from, and releasing the claim would let a second one start behind
     the first. Both are deliberate omissions. */
  function leave() {
    if (agentsSearchTimer !== null) {
      window.clearTimeout(agentsSearchTimer);
      agentsSearchTimer = null;
    }
    if (!watcher) { return; }
    watcher.stopPolling();
    watcher = null;
  }

  /* Static text re-langs itself through data-i18n; everything built from engine data
     has to be rebuilt, because "12,3 GB" and "12.3 GB" are different strings. */
  function relang() {
    rebuildAgentVolOptions();
    rebuildAgentFilterOptions();
    rebuildAgentAdvisorOptions();
    renderAll();
    updateDupesActionBar();
    syncAgentsProjectToggle();
  }

  views.explorer = {
    mount: mount,
    enter: enter,
    leave: leave,
    relang: relang,
    openAgentsTab: function () {
      switchTab('agents');
    }
  };
})();
