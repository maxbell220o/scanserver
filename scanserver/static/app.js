const basePath = document.documentElement.dataset.basePath || '';
const page = document.body.dataset.page;
const api = (path) => `${basePath}/api/${path}`;
const $ = (id) => document.getElementById(id);
let cloudConfigured = false;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function showMessage(message, isError = false, target = 'app-message') {
  const node = $(target);
  if (!node) return;
  node.textContent = message;
  node.classList.toggle('error', isError);
}

async function requestJson(path, options = {}) {
  const response = await fetch(api(path), {
    ...options,
    headers: {'Content-Type': 'application/json', ...(options.headers || {})},
  });
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error || `HTTP ${response.status}`);
    error.payload = result;
    error.status = response.status;
    throw error;
  }
  return result;
}

async function refreshStatus() {
  const status = await requestJson('status');
  cloudConfigured = status.icloud_configured;
  $('connection-status').textContent = `${status.scanner_count} Scanner verfügbar`;
  $('icloud-status').textContent = cloudConfigured ? 'iCloud verbunden' : 'iCloud-Verbindung erforderlich';
}

async function refreshFolderSelect(selectId) {
  const select = $(selectId);
  const current = select.value;
  let directories;
  try {
    ({directories} = await requestJson('directories'));
  } catch (error) {
    if (error.status !== 409) throw error;
    directories = [];
  }
  const folders = directories.length ? directories : ['Eingang'];
  select.replaceChildren(...folders.map((folder) => {
    const option = document.createElement('option');
    option.value = folder;
    option.textContent = folder;
    return option;
  }));
  if (folders.includes(current)) select.value = current;
}

async function initScanPage() {
  const scannerList = $('scanner-list');
  const scanButton = $('scan-button');
  const preview = $('scan-preview');
  const manualSave = $('manual-save');
  const cropReview = $('crop-review');
  let scanners = [];
  let selectedScanner = '';
  let currentScanId = '';
  let manualDuplexPhase = 'front';
  let currentPageUrls = [];
  let pendingSessions = [];

  function populateOptions(select, values, names = {}) {
    const current = select.value;
    select.replaceChildren(...values.map((value) => {
      const option = document.createElement('option');
      option.value = String(value);
      option.textContent = names[value] || String(value);
      return option;
    }));
    if (values.map(String).includes(current)) select.value = current;
  }

  function applyCapabilities(scanner) {
    const caps = scanner.capabilities || {};
    const sources = [];
    if (caps.has_platen !== false) sources.push('Platen');
    if (caps.has_adf) sources.push('Feeder');
    populateOptions($('scan-source'), sources.length ? sources : ['Platen', 'Feeder'], {
      Platen: 'Flachbett',
      Feeder: 'ADF / Dokumenteneinzug',
    });
    const resolutions = caps.resolutions || [150, 200, 300, 600];
    populateOptions($('scan-dpi'), resolutions, Object.fromEntries(resolutions.map((dpi) => [dpi, `${dpi} dpi`])));
    const colors = caps.color_modes || ['RGB24', 'Grayscale8', 'BlackAndWhite1'];
    populateOptions($('scan-color'), colors, {
      RGB24: 'Farbe',
      Grayscale8: 'Graustufen',
      BlackAndWhite1: 'Schwarz-Weiß',
    });
    const duplex = $('duplex-mode');
    duplex.replaceChildren(
      new Option('Einseitig', 'simplex'),
      ...(caps.adf_duplex && caps.has_adf ? [new Option('Automatisch (ADF Duplex)', 'adf')] : []),
      ...(caps.has_adf ? [new Option('Manuell (Stapel wenden)', 'manual')] : []),
    );
  }

  function renderScanners() {
    scannerList.replaceChildren();
    if (!scanners.length) {
      scannerList.append(element('p', 'muted', 'Keine Scanner gefunden. Prüfe eSCL oder verbinde ein Gerät über seine IP.'));
      scanButton.disabled = true;
      return;
    }
    if (!scanners.some((scanner) => scanner.id === selectedScanner)) selectedScanner = scanners[0].id;
    for (const scanner of scanners) {
      const card = element('label', 'scanner-card');
      const radio = document.createElement('input');
      radio.type = 'radio';
      radio.name = 'scanner';
      radio.value = scanner.id;
      radio.checked = selectedScanner === scanner.id;
      radio.addEventListener('change', () => {
        selectedScanner = scanner.id;
        applyCapabilities(scanner);
        scanButton.disabled = false;
      });
      const copy = element('span');
      copy.append(
        element('span', 'scanner-name', scanner.capabilities?.make_and_model || scanner.name),
        element('br'),
        element('span', 'scanner-address', `${scanner.host}:${scanner.port} · ${scanner.scheme.toUpperCase()}`),
      );
      card.append(radio, copy);
      scannerList.append(card);
    }
    const selected = scanners.find((scanner) => scanner.id === selectedScanner);
    if (selected) applyCapabilities(selected);
    scanButton.disabled = false;
  }

  function saveBatchState(extra = {}) {
    if (!currentScanId) return;
    sessionStorage.setItem('scanserver-pending-scan', JSON.stringify({
      scanId: currentScanId,
      pageUrls: currentPageUrls,
      pages: currentPageUrls.length,
      manualDuplexPhase,
      ...extra,
    }));
  }

  function renderPendingSessions() {
    const wrap = $('pending-scan-picker-wrap');
    const select = $('pending-scan-picker');
    wrap.hidden = pendingSessions.length < 2;
    select.replaceChildren(...pendingSessions.map((session) => {
      const option = document.createElement('option');
      option.value = session.scan_id;
      option.textContent = `${session.pages} Seite(n)${session.duplex_pending ? ' · Rückseiten ausstehend' : ''}`;
      return option;
    }));
    if (pendingSessions.some((session) => session.scan_id === currentScanId)) {
      select.value = currentScanId;
    }
  }

  function selectPendingSession(session) {
    currentScanId = session.scan_id;
    currentPageUrls = session.page_urls;
    manualDuplexPhase = session.duplex_pending ? 'back' : 'front';
    $('scan-mode').value = session.duplex_pending && session.mode === 'auto' ? 'auto' : 'manual';
    if (session.duplex_pending) {
      $('scan-source').value = 'Feeder';
      $('duplex-mode').value = 'manual';
    }
    renderPages();
    manualSave.hidden = currentPageUrls.length === 0 || session.duplex_pending;
    scanButton.textContent = session.duplex_pending ? 'Rückseiten scannen' : 'Weitere Seiten scannen';
    saveBatchState();
    renderPendingSessions();
    showMessage(
      session.duplex_pending
        ? 'Ein manueller Duplex-Scan wartet auf den Rückseitenscan.'
        : `${currentPageUrls.length} Seite(n) im offenen Scan-Stapel.`,
      false,
      'scan-status',
    );
  }

  async function refreshPendingSessions(preferredScanId = '') {
    const {sessions} = await requestJson('scans');
    pendingSessions = sessions;
    renderPendingSessions();
    if (!sessions.length) {
      currentScanId = '';
      currentPageUrls = [];
      manualDuplexPhase = 'front';
      manualSave.hidden = true;
      preview.replaceChildren();
      preview.hidden = true;
      sessionStorage.removeItem('scanserver-pending-scan');
      scanButton.textContent = 'Jetzt scannen';
      return;
    }
    const preferred = sessions.find((session) => session.scan_id === preferredScanId)
      || sessions[0];
    selectPendingSession(preferred);
  }

  function renderPages() {
    preview.replaceChildren();
    currentPageUrls.forEach((url, index) => {
      const card = element('article', 'page-card');
      const image = document.createElement('img');
      image.src = `${url}?v=${Date.now()}`;
      image.alt = `Seite ${index + 1}`;
      const heading = element('strong', 'page-number', `Seite ${index + 1}`);
      const controls = element('div', 'page-controls');
      const actions = [
        ['rotate', '↻', '90° drehen'],
        ['up', '↑', 'Nach oben'],
        ['down', '↓', 'Nach unten'],
        ['delete', '×', 'Seite löschen'],
      ];
      for (const [action, label, title] of actions) {
        const button = element('button', 'page-action', label);
        button.type = 'button';
        button.title = title;
        button.disabled = (action === 'up' && index === 0)
          || (action === 'down' && index === currentPageUrls.length - 1);
        button.addEventListener('click', () => editPage(action, index));
        controls.append(button);
      }
      card.append(image, heading, controls);
      preview.append(card);
    });
    preview.hidden = currentPageUrls.length === 0;
  }

  function acceptBatchResult(result, message) {
    currentScanId = result.scan_id;
    currentPageUrls = result.page_urls || [];
    pendingSessions = pendingSessions.filter((session) => session.scan_id !== currentScanId);
    pendingSessions.push({
      scan_id: currentScanId,
      pages: currentPageUrls.length,
      page_urls: currentPageUrls,
      mode: result.awaiting_back ? $('scan-mode').value : 'manual',
      duplex_pending: Boolean(result.awaiting_back),
    });
    renderPages();
    manualSave.hidden = currentPageUrls.length === 0 || Boolean(result.awaiting_back);
    manualDuplexPhase = result.awaiting_back ? 'back' : 'front';
    scanButton.textContent = result.awaiting_back ? 'Rückseiten scannen' : 'Weitere Seiten scannen';
    saveBatchState();
    renderPendingSessions();
    if (result.awaiting_back) {
      showMessage(result.instructions, false, 'scan-status');
    } else {
      showMessage(message || `${currentPageUrls.length} Seite(n) im Stapel.`, false, 'scan-status');
    }
  }

  async function editPage(action, index) {
    try {
      let result;
      if (action === 'rotate') {
        result = await requestJson(`scans/${currentScanId}/pages/${index}/rotate`, {
          method: 'POST',
          body: JSON.stringify({degrees: 90}),
        });
      } else if (action === 'delete') {
        result = await requestJson(`scans/${currentScanId}/pages/${index}`, {method: 'DELETE'});
        if (!result.pages) {
          pendingSessions = pendingSessions.filter((session) => session.scan_id !== currentScanId);
          currentScanId = '';
          currentPageUrls = [];
          manualDuplexPhase = 'front';
          sessionStorage.removeItem('scanserver-pending-scan');
          manualSave.hidden = true;
          scanButton.textContent = 'Jetzt scannen';
          renderPendingSessions();
        }
      } else {
        const order = currentPageUrls.map((_url, oldIndex) => oldIndex);
        const newIndex = action === 'up' ? index - 1 : index + 1;
        [order[index], order[newIndex]] = [order[newIndex], order[index]];
        result = await requestJson(`scans/${currentScanId}/reorder`, {
          method: 'POST',
          body: JSON.stringify({order}),
        });
      }
      if (result.pages) {
        currentPageUrls = result.page_urls;
        renderPages();
        saveBatchState();
      } else {
        await refreshPendingSessions();
      }
    } catch (error) {
      showMessage(error.message, true, 'scan-status');
    }
  }

  async function discoverScanners() {
    const button = $('discover-button');
    button.disabled = true;
    button.textContent = 'Suche läuft …';
    scannerList.replaceChildren(element('p', 'muted', 'Suche im lokalen Netzwerk nach eSCL-Scannern …'));
    try {
      const result = await requestJson('scanners/discover', {method: 'POST'});
      scanners = result.scanners;
      selectedScanner = scanners[0]?.id || '';
      renderScanners();
      showMessage(scanners.length ? `${scanners.length} Scanner gefunden.` : 'Keine Scanner gefunden. Nutze unten die manuelle IP-Verbindung.');
      await refreshStatus();
    } catch (error) {
      scannerList.replaceChildren(element('p', 'muted', error.message));
      showMessage(error.message, true);
    } finally {
      button.disabled = false;
      button.textContent = 'Im Netzwerk suchen';
    }
  }

  $('discover-button').addEventListener('click', discoverScanners);
  $('manual-scanner-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('button');
    button.disabled = true;
    showMessage('Prüfe eSCL-Verbindung …', false, 'scanner-manual-status');
    try {
      const scanner = await requestJson('scanners/manual', {
        method: 'POST',
        body: JSON.stringify({
          host: $('scanner-ip').value,
          port: $('scanner-port').value,
          root: $('scanner-root').value,
        }),
      });
      scanners = [...scanners.filter((item) => item.id !== scanner.id), scanner];
      selectedScanner = scanner.id;
      renderScanners();
      showMessage(`Verbunden: ${scanner.name} (${scanner.base_url})`, false, 'scanner-manual-status');
      await refreshStatus();
    } catch (error) {
      showMessage(error.message, true, 'scanner-manual-status');
    } finally {
      button.disabled = false;
    }
  });

  $('scan-button').addEventListener('click', async () => {
    if (!selectedScanner) return;
    const previousScanId = currentScanId;
    const mode = $('scan-mode').value;
    const duplexMode = $('duplex-mode').value;
    if (mode === 'auto' && !cloudConfigured) {
      showMessage('Verbinde zuerst iCloud Drive.', true, 'scan-status');
      return;
    }
    scanButton.disabled = true;
    const requestBody = {
      scanner_id: selectedScanner,
      mode,
      source: $('scan-source').value,
      dpi: Number($('scan-dpi').value),
      color: $('scan-color').value,
      duplex_mode: duplexMode,
      duplex_phase: manualDuplexPhase,
    };
    if (mode === 'manual' && currentScanId) requestBody.session_id = currentScanId;
    if (duplexMode === 'manual' && manualDuplexPhase === 'back') requestBody.session_id = currentScanId;
    showMessage('Scan läuft. Mehrere Seiten können einige Zeit benötigen.', false, 'scan-status');
    try {
      const result = await requestJson('scan', {
        method: 'POST',
        body: JSON.stringify(requestBody),
      });
      if (result.saved) {
        await refreshPendingSessions(previousScanId);
        showMessage(`In iCloud Drive gespeichert: ${result.icloud.join(', ')}`, false, 'scan-status');
        return;
      }
      acceptBatchResult(result, result.warning);
      if (mode === 'auto' && !result.awaiting_back && result.duplex_complete) return;
    } catch (error) {
      if (error.payload?.scan_id) {
        acceptBatchResult({
          scan_id: error.payload.scan_id,
          page_urls: error.payload.page_urls || [],
        }, error.message);
        manualSave.hidden = false;
      } else {
        showMessage(error.message, true, 'scan-status');
      }
    } finally {
      scanButton.disabled = !scanners.length;
    }
  });

  $('save-button').addEventListener('click', async () => {
    if (!currentScanId) return;
    if (!cloudConfigured) {
      showMessage('Verbinde iCloud Drive, um den Stapel zu speichern.', true, 'scan-status');
      return;
    }
    const button = $('save-button');
    button.disabled = true;
    try {
      const result = await requestJson(`scans/${encodeURIComponent(currentScanId)}/save`, {
        method: 'POST',
        body: JSON.stringify({
          folder: $('scan-folder').value,
          filename: $('scan-filename').value,
          format: $('scan-format').value,
        }),
      });
      pendingSessions = pendingSessions.filter((session) => session.scan_id !== currentScanId);
      currentScanId = '';
      currentPageUrls = [];
      sessionStorage.removeItem('scanserver-pending-scan');
      manualSave.hidden = true;
      renderPages();
      renderPendingSessions();
      scanButton.textContent = 'Jetzt scannen';
      showMessage(`In iCloud Drive gespeichert: ${result.icloud.join(', ')}`, false, 'scan-status');
    } catch (error) {
      showMessage(error.message, true, 'scan-status');
    } finally {
      button.disabled = false;
    }
  });

  $('clear-pages-button').addEventListener('click', async () => {
    if (!currentScanId) return;
    const clearedScanId = currentScanId;
    try {
      await requestJson(`scans/${encodeURIComponent(clearedScanId)}`, {method: 'DELETE'});
      currentScanId = '';
      currentPageUrls = [];
      pendingSessions = pendingSessions.filter((session) => session.scan_id !== clearedScanId);
      manualDuplexPhase = 'front';
      sessionStorage.removeItem('scanserver-pending-scan');
      renderPages();
      renderPendingSessions();
      manualSave.hidden = true;
      scanButton.textContent = 'Jetzt scannen';
      showMessage('Der Scan-Stapel wurde geleert.', false, 'scan-status');
    } catch (error) {
      showMessage(error.message, true, 'scan-status');
    }
  });

  $('crop-button').addEventListener('click', async () => {
    if (!currentScanId) return;
    const button = $('crop-button');
    button.disabled = true;
    try {
      const {proposals} = await requestJson(`scans/${currentScanId}/crop-proposals`);
      cropReview.replaceChildren();
      const detected = proposals.filter((proposal) => proposal.detected);
      if (!detected.length) {
        showMessage('Keine sicher erkennbaren Seitenränder gefunden.', false, 'scan-status');
        cropReview.hidden = true;
        return;
      }
      cropReview.append(element('h3', '', 'Zuschnittvorschau prüfen'));
      for (const proposal of proposals) {
        const row = element('label', 'crop-item');
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.value = proposal.index;
        checkbox.checked = proposal.detected;
        checkbox.disabled = !proposal.detected;
        const image = document.createElement('img');
        image.src = `${currentPageUrls[proposal.index]}?crop=preview&v=${Date.now()}`;
        image.alt = `Zuschnittvorschau Seite ${proposal.index + 1}`;
        row.append(checkbox, element('span', '', `Seite ${proposal.index + 1}`), image);
        cropReview.append(row);
      }
      const apply = element('button', 'button primary', 'Ausgewählte Zuschnitte übernehmen');
      apply.type = 'button';
      apply.addEventListener('click', async () => {
        const selected = [...cropReview.querySelectorAll('input:checked')].map((input) => Number(input.value));
        const result = await requestJson(`scans/${currentScanId}/crop`, {
          method: 'POST',
          body: JSON.stringify({pages: selected}),
        });
        currentPageUrls = result.page_urls;
        renderPages();
        cropReview.hidden = true;
        showMessage(`${selected.length} Seite(n) zugeschnitten.`, false, 'scan-status');
      });
      cropReview.append(apply);
      cropReview.hidden = false;
    } catch (error) {
      showMessage(error.message, true, 'scan-status');
    } finally {
      button.disabled = false;
    }
  });

  $('scan-source').addEventListener('change', () => {
    if ($('scan-source').value !== 'Feeder' && $('duplex-mode').value !== 'simplex') {
      $('duplex-mode').value = 'simplex';
    }
  });
  $('duplex-mode').addEventListener('change', () => {
    if ($('duplex-mode').value !== 'simplex') $('scan-source').value = 'Feeder';
  });
  $('pending-scan-picker').addEventListener('change', (event) => {
    const selected = pendingSessions.find((session) => session.scan_id === event.currentTarget.value);
    if (selected) selectPendingSession(selected);
  });

  try {
    scanners = (await requestJson('scanners')).scanners;
    selectedScanner = scanners[0]?.id || '';
    renderScanners();
    await refreshFolderSelect('scan-folder');
    const savedScan = JSON.parse(sessionStorage.getItem('scanserver-pending-scan') || 'null');
    await refreshPendingSessions(savedScan?.scanId || '');
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function initDirectoriesPage() {
  const list = $('directory-list');
  async function refreshDirectories() {
    const {directories} = await requestJson('directories');
    list.replaceChildren();
    if (!directories.length) {
      list.append(element('p', 'muted', 'Noch keine Ordner angelegt.'));
      return;
    }
    for (const directory of directories) {
      const row = element('div', 'directory-item');
      row.append(element('span', 'directory-icon', 'DIR'), element('strong', '', directory));
      list.append(row);
    }
  }
  $('refresh-directories').addEventListener('click', () => {
    refreshDirectories().catch((error) => showMessage(error.message, true, 'directory-status'));
  });
  $('directory-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    try {
      const result = await requestJson('directories', {
        method: 'POST',
        body: JSON.stringify({path: $('directory-path').value}),
      });
      $('directory-path').value = '';
      await refreshDirectories();
      showMessage(`Ordner „${result.directory}“ wurde angelegt.`, false, 'directory-status');
    } catch (error) {
      showMessage(error.message, true, 'directory-status');
    }
  });
  await refreshDirectories();
}

async function initRoutesPage() {
  const payload = {
    app: 'scanserver',
    version: 1,
    folder: 'Rechnungen/2026',
    filename: 'Rechnung',
    format: 'pdf',
  };
  $('qr-payload').textContent = JSON.stringify(payload, null, 2);
  $('copy-qr-payload').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(JSON.stringify(payload));
      showMessage('QR-Daten in die Zwischenablage kopiert.');
    } catch (error) {
      showMessage(`Kopieren fehlgeschlagen: ${error.message}`, true);
    }
  });
}

async function initIcloudPage() {
  async function refreshIcloudStatus() {
    const status = await requestJson('icloud/status');
    showMessage(status.configured ? 'iCloud Drive ist verbunden. Scans werden dort gespeichert.' : 'iCloud Drive ist noch nicht verbunden. Scans können erst nach der Verbindung gespeichert werden.', !status.configured, 'icloud-status-detail');
  }
  $('icloud-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const passwordInput = $('apple-password');
    try {
      const result = await requestJson('icloud/setup', {
        method: 'POST',
        body: JSON.stringify({apple_id: $('apple-id').value, password: passwordInput.value}),
      });
      passwordInput.value = '';
      if (result.needs_2fa) {
        $('icloud-verify-form').hidden = false;
        showMessage(result.prompt, false, 'icloud-status-detail');
      } else {
        showMessage('iCloud Drive ist verbunden.', false, 'icloud-status-detail');
        await refreshStatus();
      }
    } catch (error) {
      passwordInput.value = '';
      showMessage(error.message, true, 'icloud-status-detail');
    }
  });
  $('icloud-verify-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    try {
      const result = await requestJson('icloud/verify', {
        method: 'POST',
        body: JSON.stringify({code: $('apple-code').value}),
      });
      $('apple-code').value = '';
      if (!result.needs_2fa) {
        $('icloud-verify-form').hidden = true;
        showMessage('iCloud Drive ist verbunden.', false, 'icloud-status-detail');
        await refreshStatus();
      } else {
        showMessage(result.prompt, false, 'icloud-status-detail');
      }
    } catch (error) {
      showMessage(error.message, true, 'icloud-status-detail');
    }
  });
  await refreshIcloudStatus();
}

refreshStatus().catch((error) => showMessage(`Status konnte nicht geladen werden: ${error.message}`, true));
if (page === 'scan') initScanPage().catch((error) => showMessage(error.message, true));
if (page === 'directories') initDirectoriesPage().catch((error) => showMessage(error.message, true, 'directory-status'));
if (page === 'routes') initRoutesPage().catch((error) => showMessage(error.message, true));
if (page === 'icloud') initIcloudPage().catch((error) => showMessage(error.message, true, 'icloud-status-detail'));
