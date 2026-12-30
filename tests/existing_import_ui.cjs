const test = require('node:test');
const assert = require('node:assert/strict');
const { workspaceFixture, StoreUI } = require('./workspace_fixture.cjs');

const deferred = () => {
  let resolve, reject;
  const promise = new Promise((ok, bad) => { resolve = ok; reject = bad; });
  return { promise, resolve, reject };
};

function setup(apiImpl, confirmImpl = () => true) {
  const f = workspaceFixture();
  const logs = [], toasts = [];
  f.context.api = apiImpl;
  f.context.act = async (_label, work) => work();
  f.context.log = (m, t) => logs.push([m, t]);
  f.context.toast = (m, e) => toasts.push([m, e]);
  const storeUI = StoreUI.mount({
    document: f.context.document,
    window: f.context.window,
    location: f.context.location,
    $: f.el,
    esc: f.context.esc,
    shared: f.shared,
    installing: new Set(),
    api: (...a) => f.context.api(...a),
    act: (...a) => f.context.act(...a),
    confirm: confirmImpl,
    log: f.context.log,
    toast: f.context.toast,
    hooks: {
      getTabDirty: () => f.connUI.tabDirty,
      getWorkspace: () => f.connUI.workspace,
      renderHome: () => f.context.renderHome(),
      showPage: () => f.context.showPage(),
      selectApps: (...a) => f.connUI.selectApps(...a),
      selectLibrary: (...a) => f.connUI.selectLibrary(...a),
    },
  });
  return { f, storeUI, logs, toasts };
}

test('import-existing scan, selection, cancel, import, and filtering in Installed library', async () => {
  const calls = [];
  const sampleReport = {
    scan_token: 'tok-1',
    target: { key: 'headset:aaaaaaaaaaaaaaaa', headset_id: 'aaaaaaaaaaaaaaaa', device_id: 'dev-a' },
    steam_account: '111111',
    steam_account_state: 'active',
    steam_running: true,
    warnings: [],
    candidates: [
      {
        id: 'imp_0000000000000001',
        kind: 'android_shortcut',
        category: 'android',
        name: 'External VR Player',
        source_label: 'Android / Lepton shortcut',
        package: 'org.ext.vrplayer',
        vr: true,
        launcher: { method: 'steam_shortcut', appid: 3200000001, game_id: '13743895380736802816', steam_account: '111111' },
        launch_supported: true,
        launch_note: 'Safe open via existing Steam shortcut',
        recommended: true,
        notes: [],
      },
      {
        id: 'imp_0000000000000002',
        kind: 'flatpak',
        category: 'flatpak',
        name: 'VLC',
        source_label: 'Flatpak (user)',
        flatpak_id: 'org.videolan.VLC',
        vr: false,
        launcher: { method: 'none' },
        launch_supported: false,
        launch_note: 'Reference only — no Steam shortcut',
        recommended: false,
        already_visible_in: 'Apps → Linux apps',
        notes: [],
      },
    ],
    already_managed: [{ name: 'FC App', source_label: 'Frame Control Android', status: 'already_managed', reason: 'Already managed.' }],
    skipped: [{ name: 'Broken App', source_label: 'Steam shortcut', status: 'stale', reason: 'Target launcher missing.' }],
  };
  const importedItem = {
    ...sampleReport.candidates[0],
    imported: true,
    running: false,
    status: 'ready',
    status_label: 'Ready to open',
    status_detail: 'Opens via existing Steam shortcut without altering files.',
  };

  const { f, storeUI } = setup(async (path, body) => {
    calls.push([path, body]);
    if (path === '/api/imported' && body?.action === 'scan') return sampleReport;
    if (path === '/api/imported' && body?.action === 'import') {
      return { message: 'Imported 1 existing app by reference.', imported: [importedItem], skipped: [], items: [importedItem] };
    }
    return { apps: [], imported: [importedItem] };
  });

  // Open modal -> scans and pre-selects only recommended candidate
  await storeUI.openExistingImport();
  assert.equal(f.el('existingImportDlg').open, true);
  assert.equal(storeUI.existingScan.selected.size, 1);
  assert.equal(storeUI.existingScan.selected.has('imp_0000000000000001'), true);
  assert.equal(f.el('existingImportGo').disabled, false);
  assert.match(f.el('existingImportSkippedSummary').textContent, /\(2\)/);

  // Cancel leaves library untouched
  storeUI.closeExistingImport();
  assert.equal(f.el('existingImportDlg').open, false);
  assert.equal(storeUI.importedApps.length, 0);

  // Re-open and confirm import
  await storeUI.openExistingImport();
  await storeUI.confirmExistingImport();
  assert.equal(f.el('existingImportDlg').open, false);
  assert.equal(storeUI.importedApps.length, 1);
  assert.match(f.el('andApps').innerHTML, /External VR Player/);
  assert.match(f.el('libSummary').textContent, /1 imported/);

  // Filter by Imported chip
  storeUI.libState.filter = 'imported';
  storeUI.renderLibrary();
  assert.equal(f.el('libFilterLabel').textContent, 'Imported');
  assert.match(f.el('andApps').innerHTML, /External VR Player/);

  // Search filter
  storeUI.libState.q = 'nonexistent';
  storeUI.renderLibrary();
  assert.match(f.el('andApps').innerHTML, /Nothing matches/);
});

test('failed and empty rescans clear the previous selection and guidance', async () => {
  const { f, storeUI } = setup(async () => ({
    scan_token: 'first', candidates: [{ id: 'one', name: 'Player', recommended: true }],
  }));
  await storeUI.openExistingImport();
  assert.equal(f.el('existingImportGo').disabled, false);

  f.context.api = async () => { throw new Error('Disconnected'); };
  await storeUI.scanExistingApps();
  assert.match(f.el('existingImportError').textContent, /Disconnected/);
  assert.match(f.el('existingImportStatus').textContent, /Rescan/);
  assert.equal(f.el('existingImportSelectionNote').textContent, '');
  assert.equal(f.el('existingImportGo').disabled, true);
  assert.equal(f.el('existingImportList').innerHTML, '');

  f.context.api = async () => ({ scan_token: 'second', candidates: [] });
  await storeUI.scanExistingApps();
  assert.equal(f.el('existingImportError').hidden, true);
  assert.match(f.el('existingImportStatus').textContent, /0 ready/);
  assert.equal(f.el('existingImportSelectionNote').textContent, '');
  assert.equal(f.el('existingImportGo').disabled, true);
});

test('headset switch mid-scan discards stale discovery results and closes modal', async () => {
  const pending = deferred();
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/imported' && body?.action === 'scan') return pending.promise;
    return { apps: [], imported: [] };
  });

  const scanPromise = storeUI.openExistingImport();
  assert.equal(f.el('existingImportDlg').open, true);
  assert.equal(storeUI.existingScan.busy, true);

  // Simulate switching headsets while scan is still in flight
  f.shared.devGen++;
  storeUI.clearOnSwitch();
  assert.equal(f.el('existingImportDlg').open, false);

  pending.resolve({
    scan_token: 'stale-tok',
    candidates: [{ id: 'imp_1111111111111111', name: 'Old Headset App', recommended: true }],
  });
  await scanPromise;
  assert.equal(storeUI.existingScan.token, null);
  assert.equal(storeUI.importedApps.length, 0);
});

test('imported details modal hides Open for wrong_account/stale items and respects remove confirmation cancel', async () => {
  let removed = 0;
  let confirmAnswer = false;
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/imported' && body?.action === 'remove') {
      removed++;
      return { message: 'Removed reference only.' };
    }
    return { apps: [], imported: [] };
  }, () => confirmAnswer);

  storeUI.importedApps = [{
    id: 'imp_aaaaaaaaaaaaaaaa',
    kind: 'shortcut',
    category: 'shortcut',
    name: 'Other Account Shortcut',
    source_label: 'Steam non-Steam shortcut',
    launcher: { method: 'steam_shortcut', appid: 3200000099, steam_account: '111111' },
    steam_account: '111111',
    status: 'wrong_account',
    status_label: 'Different Steam account',
    status_detail: 'Belongs to Steam account #111111.',
    launch_supported: false,
    notes: [],
  }];
  storeUI.renderLibrary();
  assert.doesNotMatch(f.el('andApps').innerHTML, /data-imp="launch"/);

  storeUI.openInstalledImported('imp_aaaaaaaaaaaaaaaa');
  assert.equal(f.el('installedDetail').open, true);
  assert.match(f.el('installedDetailBody').innerHTML, /Different Steam account/);
  assert.doesNotMatch(f.el('installedDetailBody').innerHTML, /data-imp="launch"/);
  assert.match(f.el('installedDetailBody').innerHTML, /Remove reference/);

  // Cancelling remove confirmation does not call backend or drop item
  const removeBtn = {
    dataset: { imp: 'remove', impId: 'imp_aaaaaaaaaaaaaaaa', name: 'Other Account Shortcut' },
    disabled: false,
    textContent: 'Remove reference…',
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  };
  await f.listeners['body-click']({ target: removeBtn });
  assert.equal(removed, 0);
  assert.equal(storeUI.importedApps.length, 1);

  // Confirming remove calls /api/imported remove and removes reference from UI
  confirmAnswer = true;
  await f.listeners['body-click']({ target: removeBtn });
  assert.equal(removed, 1);
  assert.equal(storeUI.importedApps.length, 0);
  assert.equal(f.el('installedDetail').open, false);
});

test('direct #sideloaded open loads /api/imported without breaking Android, avoids duplicates after #apps, and guards headset switch', async () => {
  const apiCalls = [];
  const heroic = {
    id: 'imp_bbbbbbbbbbbbbbbb',
    kind: 'shortcut',
    category: 'shortcut',
    name: 'Heroic Games',
    source_label: 'Steam non-Steam shortcut',
    launcher: { method: 'steam_shortcut', appid: 3200000103, steam_account: '111111' },
    steam_account: '111111',
    status: 'ready',
    status_label: 'Ready to open',
    status_detail: 'Opens via existing Steam shortcut.',
    launch_supported: true,
    notes: [],
  };

  let importedResponse = () => Promise.resolve({ items: [heroic], target: { key: 'headset:aaa' } });
  const { f, storeUI } = setup(async (path, body) => {
    apiCalls.push([path, body]);
    if (path === '/api/imported' && !body) return importedResponse();
    if (path === '/api/android' && !body) {
      return { apps: [{ package: 'org.fc.app', label: 'FC App', vr: false, running: false }], imported: [heroic] };
    }
    return { items: [] };
  });
  f.context.loadAndroid = () => storeUI.loadAndroid();
  f.context.loadImported = () => storeUI.loadImported();
  f.el('andApps').innerHTML = '<div class="sub">Loading…</div>';

  // 1. Direct open #sideloaded loads /api/imported (not /api/android) and renders #importedShortcutsList
  f.navigate('#sideloaded');
  await new Promise(r => setImmediate(r));
  assert.equal(apiCalls.filter(([p]) => p === '/api/imported').length, 1);
  assert.equal(apiCalls.filter(([p]) => p === '/api/android').length, 0);
  assert.equal(f.el('importedShortcutsList').hidden, false);
  assert.match(f.el('importedShortcutsList').innerHTML, /Heroic Games/);
  // Android tab remains dirty and #andApps placeholder untouched until Apps is visited
  assert.equal(f.connUI.tabDirty.android, true);
  assert.equal(f.el('andApps').innerHTML, '<div class="sub">Loading…</div>');

  // 2. Visiting #apps loads /api/android; returning to #sideloaded does NOT trigger a duplicate /api/imported read
  apiCalls.length = 0;
  f.navigate('#apps');
  await new Promise(r => setImmediate(r));
  assert.equal(apiCalls.filter(([p]) => p === '/api/android').length, 1);
  assert.equal(f.connUI.tabDirty.android, false);
  assert.equal(f.connUI.tabDirty.imported, false);
  assert.match(f.el('andApps').innerHTML, /FC App/);
  assert.match(f.el('andApps').innerHTML, /Heroic Games/);

  apiCalls.length = 0;
  f.navigate('#sideloaded');
  await new Promise(r => setImmediate(r));
  assert.equal(apiCalls.filter(([p]) => p === '/api/imported').length, 0);
  assert.equal(f.el('importedShortcutsList').hidden, false);
  assert.match(f.el('importedShortcutsList').innerHTML, /Heroic Games/);

  // 3. Stale /api/imported response across headset switch is discarded and new headset reloads cleanly
  const stalePending = deferred();
  importedResponse = () => stalePending.promise;
  f.connUI.markTabsDirty();
  f.connUI.loadActiveTab();
  // Switch headset while previous /api/imported is still in flight
  f.shared.devGen++;
  storeUI.clearOnSwitch();
  assert.equal(f.el('importedShortcutsList').hidden, true);
  assert.equal(storeUI.importedApps.length, 0);

  // Resolve stale Headset A response after switch -> must NOT leak into Headset B!
  stalePending.resolve({ items: [heroic], target: { key: 'headset:aaa' } });
  await new Promise(r => setImmediate(r));
  assert.equal(storeUI.importedApps.length, 0);
  assert.equal(f.el('importedShortcutsList').hidden, true);

  // Now Headset B loads with empty imports, then switch back to Headset A restores Heroic Games
  importedResponse = () => Promise.resolve({ items: [], target: { key: 'headset:bbb' } });
  f.connUI.reloadAll();
  await new Promise(r => setImmediate(r));
  assert.equal(f.el('importedShortcutsList').hidden, true);

  f.shared.devGen++;
  storeUI.clearOnSwitch();
  importedResponse = () => Promise.resolve({ items: [heroic], target: { key: 'headset:aaa' } });
  f.connUI.reloadAll();
  await new Promise(r => setImmediate(r));
  assert.equal(f.el('importedShortcutsList').hidden, false);
  assert.match(f.el('importedShortcutsList').innerHTML, /Heroic Games/);
});

test('simultaneous A+B account saves render distinct account labels, guard Open, and remove independently', async () => {
  const removedIds = [];
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/imported' && body?.action === 'remove') {
      removedIds.push(body.id);
      return { message: 'Removed reference only.' };
    }
    return { apps: [], imported: [] };
  });

  storeUI.importedApps = [
    {
      id: 'imp_1111111111111111',
      kind: 'flatpak',
      category: 'flatpak',
      name: 'Firefox',
      source_label: 'Flatpak (user)',
      flatpak_id: 'org.mozilla.firefox',
      launcher: { method: 'steam_shortcut', appid: 3200000104, steam_account: '111111' },
      steam_account: '111111',
      status: 'wrong_account',
      status_label: 'Different Steam account',
      status_detail: 'Belongs to Steam account #111111.',
      launch_supported: false,
      notes: [],
    },
    {
      id: 'imp_2222222222222222',
      kind: 'flatpak',
      category: 'flatpak',
      name: 'Firefox',
      source_label: 'Flatpak (user)',
      flatpak_id: 'org.mozilla.firefox',
      launcher: { method: 'steam_shortcut', appid: 3200000222, steam_account: '222222' },
      steam_account: '222222',
      status: 'ready',
      status_label: 'Ready to open',
      status_detail: 'Opens via existing Steam shortcut.',
      launch_supported: true,
      notes: [],
    },
    {
      id: 'imp_3333333333333333',
      kind: 'devkit',
      category: 'devkit',
      name: 'Valve Client Build',
      source_label: 'External Devkit game',
      devkit_id: 'ValveClientBuild',
      launcher: { method: 'devkit', devkit_id: 'ValveClientBuild', appid: 3200000105, steam_account: '111111' },
      steam_account: '111111',
      status: 'wrong_account',
      status_label: 'Different Steam account',
      status_detail: 'Belongs to Steam account #111111.',
      launch_supported: false,
      notes: [],
    },
    {
      id: 'imp_4444444444444444',
      kind: 'devkit',
      category: 'devkit',
      name: 'Valve Client Build',
      source_label: 'External Devkit game',
      devkit_id: 'ValveClientBuild',
      launcher: { method: 'devkit', devkit_id: 'ValveClientBuild', appid: 3200000223, steam_account: '222222' },
      steam_account: '222222',
      status: 'ready',
      status_label: 'Ready to open',
      status_detail: 'Opens via existing Steam Devkit game ID.',
      launch_supported: true,
      notes: [],
    },
  ];
  storeUI.renderLibrary();

  const libHtml = f.el('andApps').innerHTML;
  assert.match(libHtml, /Account #111111/);
  assert.match(libHtml, /Account #222222/);
  // Open button rendered ONLY for account 222222's ready items, never for account 111111's wrong_account items
  assert.match(libHtml, /data-imp="launch" data-imp-id="imp_2222222222222222"/);
  assert.match(libHtml, /data-imp="launch" data-imp-id="imp_4444444444444444"/);
  assert.doesNotMatch(libHtml, /data-imp="launch" data-imp-id="imp_1111111111111111"/);
  assert.doesNotMatch(libHtml, /data-imp="launch" data-imp-id="imp_3333333333333333"/);

  const sideHtml = f.el('importedShortcutsList').innerHTML;
  assert.match(sideHtml, /Account #111111/);
  assert.match(sideHtml, /Account #222222/);

  // Removing account 111111's Firefox leaves account 222222's Firefox intact
  const removeBtn = {
    dataset: { imp: 'remove', impId: 'imp_1111111111111111', name: 'Firefox' },
    disabled: false,
    textContent: 'Remove reference…',
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  };
  await f.listeners['body-click']({ target: removeBtn });
  assert.deepEqual(removedIds, ['imp_1111111111111111']);
  assert.equal(storeUI.importedApps.some(x => x.id === 'imp_1111111111111111'), false);
  assert.equal(storeUI.importedApps.some(x => x.id === 'imp_2222222222222222'), true);
});

test('imported app checks F-Droid only on request and applies only the confirmed plan on the same headset', async () => {
  const item = { id: 'imp_aaaaaaaaaaaaaaaa', kind: 'android_shortcut', package: 'org.example.reader',
    android_folder: 'org.example.reader', name: 'Reader', version_code: 7, can_check_update: true, status: 'ready', category: 'android' };
  const calls = [], prompts = [];
  const target = { headset_id: 'aaaaaaaaaaaaaaaa' };
  let accept = false, check = () => ({ current: 7, available: 9, package: item.package, token: 'plan' });
  const { f, storeUI } = setup(async (path, body) => {
    if (!body || body.action === 'refresh') return { items: [item], target };
    calls.push(body);
    if (body.action === 'check-update') return check();
    if (body.action === 'apply-update') return { message: 'Updated app.apk' };
    assert.fail(body.action);
  }, message => { prompts.push(message); return accept; });
  await storeUI.loadImported();
  storeUI.openInstalledImported(item.id);
  assert.match(f.el('installedDetailBody').innerHTML, /Check F-Droid/);
  assert.equal(calls.length, 0);
  const click = () => f.listeners['body-click']({ target: {
    dataset: { imp: 'check-update', impId: item.id, name: item.name },
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  }});
  await click();
  assert.deepEqual(calls.map(b => b.action), ['check-update']);
  assert.match(prompts[0], /org.example.reader/);
  assert.match(prompts[0], /7.*9/);
  assert.match(prompts[0], /app.apk/);
  accept = true;
  await click();
  assert.deepEqual(calls.at(-1), { action: 'apply-update', id: item.id, ...target, token: 'plan' });
  check = () => ({ message: 'No newer compatible version.' });
  await click();
  assert.match(f.el('installedDetailBody').innerHTML, /No newer compatible version/);
  const pending = deferred();
  check = () => pending.promise;
  const waiting = click();
  f.shared.devGen++;
  pending.resolve({ current: 7, available: 10, package: item.package, token: 'stale' });
  await waiting;
  assert.equal(prompts.length, 2);
  assert.equal(calls.filter(b => b.action === 'apply-update').length, 1);
});

test('closing Details keeps terminal results without reopening or prompting from a past check', async () => {
  const item = { id: 'imp_aaaaaaaaaaaaaaaa', name: 'Reader', package: 'org.example.reader',
    version_code: 7, can_check_update: true, status: 'ready' };
  const offer = { current: 7, available: 9, package: item.package, token: 'one' };
  const applying = deferred(), started = deferred();
  let checking = deferred(), prompts = 0;
  const { f, storeUI } = setup(async (path, body) => {
    if (!body) return { items: [item], target: { headset_id: 'aaaaaaaaaaaaaaaa' } };
    if (body.action === 'check-update') return checking.promise;
    if (body.action === 'apply-update') { started.resolve(); return applying.promise; }
    assert.fail(body.action);
  }, () => { prompts++; return true; });
  await storeUI.loadImported();
  const open = () => storeUI.openInstalledImported(item.id);
  const click = () => f.listeners['body-click']({ target: {
    dataset: { imp: 'check-update', impId: item.id },
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  }});
  const dialog = f.el('installedDetail'), body = f.el('installedDetailBody');
  open();
  const first = click();
  dialog.close();
  checking.resolve({ message: 'No newer version.' });
  await first;
  assert.equal(dialog.open, false);
  open();
  assert.match(body.innerHTML, /No newer version/);
  checking = deferred();
  const second = click();
  dialog.close();
  open();
  checking.resolve(offer);
  await second;
  assert.equal(prompts, 0);
  assert.doesNotMatch(body.innerHTML, /Checking F-Droid…/);
  const third = click();
  await started.promise;
  dialog.close();
  applying.reject(new Error('Connection lost. Refresh status before trying again.'));
  await third;
  assert.equal(dialog.open, false);
  assert.equal(storeUI.importedPending.size, 0);
  open();
  assert.match(body.innerHTML, /Connection lost. Refresh status before trying again/);
  assert.doesNotMatch(body.innerHTML, /Downloading and verifying/);
  assert.equal(prompts, 1);
});

async function interruptImportedUpdate(stage) {
  const item = { id: 'imp_aaaaaaaaaaaaaaaa', name: 'Reader', package: 'org.example.reader',
    version_code: 210, can_check_update: true, status: 'ready' };
  const original = { headset_id: 'aaaaaaaaaaaaaaaa' };
  const offer = { current: 210, available: 211, package: item.package, token: 'offer' };
  const pending = deferred(), started = deferred(), calls = [], prompts = [];
  let target = original;
  const refreshes = [];
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/android') {
      if (target) return { apps: [], imported: [{ ...item }], imported_meta: { target } };
      return { apps: [], imported: [], imported_error: 'timeout',
        imported_meta: { target: null, steam_account: null, steam_account_state: 'none', steam_running: null } };
    }
    assert.equal(path, '/api/imported');
    if (body.action === 'refresh') {
      refreshes.push(target);
      if (!target) throw new Error('Discovery still unavailable');
      return { items: [{ ...item }], target };
    }
    calls.push(body);
    if (body.action === stage) { started.resolve(); return pending.promise; }
    if (body.action === 'check-update') return offer;
    assert.fail(body.action);
  }, message => { prompts.push(message); return true; });
  const dialog = f.el('installedDetail'), details = f.el('installedDetailBody');
  await storeUI.loadAndroid();
  storeUI.openInstalledImported(item.id);
  const done = f.listeners['body-click']({ target: {
    dataset: { imp: 'check-update', impId: item.id },
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  }});
  await started.promise;
  assert.equal(storeUI.importedPending.has(item.id), true);
  const generation = f.shared.devGen;
  dialog.close();
  target = null;
  await storeUI.loadAndroid();
  assert.equal(f.shared.devGen, generation);
  assert.equal(storeUI.importedApps.length, 0);
  async function reopen(headset = original, version = 210) {
    target = headset;
    item.version_code = version;
    await storeUI.loadAndroid();
    storeUI.openInstalledImported(item.id);
    assert.equal(dialog.open, true);
    assert.equal(storeUI.importedPending.size, 0);
    const status = details.innerHTML.match(/role="status">([^<]*)</)?.[1];
    assert.ok(status, 'update status should be visible after recovery');
    assert.doesNotMatch(status, /Checking F-Droid|Downloading and verifying/);
    return status;
  }
  return { f, storeUI, pending, done, dialog, offer, calls, prompts, refreshes, reopen,
    async replaceItem() {
      target = original;
      item.package = 'org.example.other';
      item.imported_at = 1234;
      await storeUI.loadAndroid();
      storeUI.openInstalledImported(item.id);
    },
  };
}

for (const outcome of ['current', 'offer', 'updated', 'failed']) {
  test(`same-headset discovery timeout during an imported update retains the ${outcome} result`, async () => {
    const applying = outcome === 'updated' || outcome === 'failed';
    const run = await interruptImportedUpdate(applying ? 'apply-update' : 'check-update');
    if (outcome === 'failed') run.pending.reject(new Error('Connection lost. Refresh status before trying again.'));
    else if (outcome === 'updated') run.pending.resolve({ message: 'Updated app.apk. Backup saved as old.bak.' });
    else if (outcome === 'current') run.pending.resolve({ message: 'No newer compatible version.' });
    else run.pending.resolve(run.offer);
    await run.done;
    assert.equal(run.dialog.open, false);
    assert.equal(run.refreshes.length, 0);
    assert.equal(run.prompts.length, applying ? 1 : 0);
    assert.deepEqual(run.calls.map(b => b.action), applying ? ['check-update', 'apply-update'] : ['check-update']);
    // A second failed listing must not consume the result before the original headset returns.
    await run.storeUI.loadAndroid();
    const status = await run.reopen(undefined, outcome === 'updated' ? 211 : 210);
    if (outcome === 'failed') assert.match(status, /Connection lost.*Refresh status/);
    if (outcome === 'updated') assert.match(status, /Updated app\.apk.*old\.bak/);
    if (outcome === 'current') assert.match(status, /No newer compatible version/);
    if (outcome === 'offer') assert.match(status, /check again/i);
    assert.equal(run.prompts.length, applying ? 1 : 0);
  });
}

test('an older post-update refresh cannot replace a newly discovered reference', async () => {
  const target = { headset_id: 'aaaaaaaaaaaaaaaa' };
  const item = { id: 'imp_aaaaaaaaaaaaaaaa', name: 'Reader', package: 'org.example.reader',
    version_code: 210, can_check_update: true, status: 'ready' };
  const started = deferred(), refresh = deferred();
  let listed = item;
  const { f, storeUI } = setup(async (path, body) => {
    if (path === '/api/android') return { apps: [], imported: [listed], imported_meta: { target } };
    if (body.action === 'check-update') return { current: 210, available: 211, package: item.package, token: 'plan' };
    if (body.action === 'apply-update') return { message: 'Saved previous APK as old.bak.' };
    if (body.action === 'refresh') { started.resolve(); return refresh.promise; }
    assert.fail(body.action);
  });
  await storeUI.loadAndroid();
  storeUI.openInstalledImported(item.id);
  const done = f.listeners['body-click']({ target: {
    dataset: { imp: 'check-update', impId: item.id },
    closest(sel) { return sel === '[data-imp]' ? this : null; },
  }});
  await started.promise;
  listed = { ...item, name: 'Replacement', package: 'org.example.other', imported_at: 1234 };
  await storeUI.loadAndroid();
  refresh.resolve({ items: [{ ...item, version_code: 211 }], target });
  await done;
  assert.equal(storeUI.importedApps[0].package, listed.package);
  assert.match(f.el('installedDetailBody').innerHTML, /Replacement/);
  assert.doesNotMatch(f.el('installedDetailBody').innerHTML, /old\.bak/);
});

test('a recovered listing with a different headset ID cannot inherit the previous update notice', async () => {
  const run = await interruptImportedUpdate('apply-update');
  run.pending.reject(new Error('Original headset lost. Refresh status before trying again.'));
  await run.done;
  const status = await run.reopen({ headset_id: 'bbbbbbbbbbbbbbbb' });
  assert.doesNotMatch(status, /Original headset lost|Refresh status before trying again/);
  assert.equal(run.prompts.length, 1);
});

for (const stage of ['check-update', 'apply-update']) {
  test(`a new reference reusing the ID during ${stage} gets no old prompt, notice or refresh`, async () => {
    const run = await interruptImportedUpdate(stage);
    await run.replaceItem();
    run.pending.resolve(stage === 'check-update' ? run.offer : { message: 'Updated previous app.' });
    await run.done;
    assert.doesNotMatch(await run.reopen(), /Updated previous app|update is available/i);
    assert.equal(run.refreshes.length, 0);
    assert.equal(run.prompts.length, stage === 'check-update' ? 0 : 1);
    assert.equal(run.calls.filter(b => b.action === 'apply-update').length, stage === 'check-update' ? 0 : 1);
  });

  test(`switching headsets during interrupted ${stage} drops old consent and notices for the same app ID`, async () => {
    const run = await interruptImportedUpdate(stage);
    run.f.shared.devGen++;
    run.storeUI.clearOnSwitch();
    const other = { headset_id: 'bbbbbbbbbbbbbbbb' };
    const initial = await run.reopen(other);
    if (stage === 'check-update') run.pending.resolve(run.offer);
    else run.pending.reject(new Error('Old headset lost. Refresh status before trying again.'));
    await run.done;
    assert.equal(await run.reopen(other), initial);
    assert.equal(run.refreshes.length, 0);
    assert.equal(run.prompts.length, stage === 'check-update' ? 0 : 1);
    assert.equal(run.calls.filter(b => b.action === 'apply-update').length, stage === 'check-update' ? 0 : 1);
  });
}
