const basePath = document.documentElement.dataset.basePath || '';
const page = document.body.dataset.page;
const api = (path) => `${basePath}/api/${path}`;
const $ = (id) => document.getElementById(id);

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
    throw error;
  }
  return result;
}

async function refreshStatus() {
  const status = await requestJson('status');
  $('connection-status').textContent = `${status.scanner_count} Scanner verfügbar`;
  $('icloud-status').textContent = status.icloud_configured ? 'iCloud verbunden' : 'iCloud nicht verbunden';
}

async function refreshFolderSelect(selectId) {
  const {directories} = await requestJson('directories');
  const select = $(selectId);
  const current = select.value;
  const folders = directories.length ? directories : ['Eingang'];
  select.replaceChildren(...folders.map((folder) => {
    const option = document.createElement('option');
    option.value = folder;
    option.textContent = folder;
    return option;
  }));
  if (folders.includes(current)) select.value = current;
}

function safeFilePart(value) {
  return value.replace(/[^a-z0-9_-]+/gi, '-').replace(/^-+|-+$/g, '') || 'qr-code';
}

async function initScanPage() {
  const scannerList = $('scanner-list');
  const scanButton = $('scan-button');
  const preview = $('scan-preview');
  const manualSave = $('manual-save');
  let scanners = [];
  let selectedScanner = '';
  let currentScanId = '';

  function showPendingScan(scanId, pageUrls, pages) {
    currentScanId = scanId;
    sessionStorage.setItem('scanserver-pending-scan', JSON.stringify({
      scanId,
      pageUrls,
      pages,
    }));
    preview.replaceChildren(...pageUrls.map((url, index) => {
      const image = document.createElement('img');
      image.src = `${url}?t=${Date.now()}`;
      image.alt = `Scan-Seite ${index + 1}`;
      return image;
    }));
    preview.hidden = false;
    manualSave.hidden = false;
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
        scanButton.disabled = false;
      });
      const copy = element('span');
      copy.append(
        element('span', 'scanner-name', scanner.name),
        element('br'),
        element('span', 'scanner-address', `${scanner.host}:${scanner.port} · ${scanner.scheme.toUpperCase()}`),
      );
      card.append(radio, copy);
      scannerList.append(card);
    }
    scanButton.disabled = false;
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
    scanButton.disabled = true;
    preview.replaceChildren();
    preview.hidden = true;
    manualSave.hidden = true;
    showMessage('Scan läuft. Mehrere Seiten können einige Zeit benötigen.', false, 'scan-status');
    try {
      const result = await requestJson('scan', {
        method: 'POST',
        body: JSON.stringify({
          scanner_id: selectedScanner,
          mode: $('scan-mode').value,
          source: $('scan-source').value,
          dpi: Number($('scan-dpi').value),
          color: $('scan-color').value,
        }),
      });
      if (result.saved) {
        sessionStorage.removeItem('scanserver-pending-scan');
        showMessage(`Automatisch gespeichert: ${result.saved.join(', ')}${result.icloud.length ? ' · iCloud-Synchronisierung abgeschlossen.' : ''}`, false, 'scan-status');
        return;
      }
      showPendingScan(result.scan_id, result.page_urls, result.pages);
      manualSave.hidden = $('scan-mode').value !== 'manual';
      showMessage(`${result.pages} Seite(n) gescannt.`, false, 'scan-status');
    } catch (error) {
      if (error.payload?.scan_id) {
        showPendingScan(
          error.payload.scan_id,
          error.payload.page_urls || [],
          (error.payload.page_urls || []).length,
        );
      }
      showMessage(error.message, true, 'scan-status');
    } finally {
      scanButton.disabled = !scanners.length;
    }
  });

  $('save-button').addEventListener('click', async () => {
    if (!currentScanId) return;
    const button = $('save-button');
    button.disabled = true;
    try {
      const result = await requestJson(`scans/${encodeURIComponent(currentScanId)}/save`, {
        method: 'POST',
        body: JSON.stringify({
          folder: $('scan-folder').value,
          filename: $('scan-filename').value,
          format: $('scan-format').value,
          icloud: $('scan-icloud').checked,
        }),
      });
      currentScanId = '';
      sessionStorage.removeItem('scanserver-pending-scan');
      manualSave.hidden = true;
      showMessage(`Gespeichert: ${result.saved.join(', ')}${result.icloud.length ? ' · iCloud-Synchronisierung abgeschlossen.' : ''}`, false, 'scan-status');
    } catch (error) {
      showMessage(error.message, true, 'scan-status');
    } finally {
      button.disabled = false;
    }
  });

  try {
    scanners = (await requestJson('scanners')).scanners;
    selectedScanner = scanners[0]?.id || '';
    renderScanners();
    await refreshFolderSelect('scan-folder');
    const savedScan = JSON.parse(sessionStorage.getItem('scanserver-pending-scan') || 'null');
    if (savedScan?.scanId && Array.isArray(savedScan.pageUrls)) {
      $('scan-mode').value = 'manual';
      showPendingScan(savedScan.scanId, savedScan.pageUrls, savedScan.pages);
      showMessage(`${savedScan.pages} Seite(n) noch nicht gespeichert.`, false, 'scan-status');
    }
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
  const list = $('route-list');
  async function refreshRoutes() {
    const {routes} = await requestJson('routes');
    list.replaceChildren();
    if (!routes.length) {
      list.append(element('p', 'muted', 'Noch keine QR-Regeln angelegt.'));
      return;
    }
    for (const route of routes) {
      const row = element('div', 'route-item');
      const copy = element('div');
      copy.append(
        element('strong', '', route.code),
        element('div', 'route-meta', `${route.folder} · ${route.format.toUpperCase()}${route.icloud ? ' · iCloud' : ''}`),
      );
      const actions = element('div', 'route-actions');
      const qr = document.createElement('img');
      qr.className = 'route-qr';
      qr.alt = `QR-Code für ${route.code}`;
      qr.src = api(`routes/${encodeURIComponent(route.id)}/qr.png`);
      const download = document.createElement('a');
      download.href = qr.src;
      download.download = `scan-${safeFilePart(route.code)}.png`;
      download.title = 'QR-Code herunterladen';
      download.append(qr);
      const remove = element('button', 'link-button', 'Entfernen');
      remove.type = 'button';
      remove.addEventListener('click', async () => {
        try {
          await requestJson(`routes/${encodeURIComponent(route.id)}`, {method: 'DELETE'});
          await refreshRoutes();
        } catch (error) {
          showMessage(error.message, true, 'route-status');
        }
      });
      actions.append(download, remove);
      row.append(copy, actions);
      list.append(row);
    }
  }

  $('refresh-routes').addEventListener('click', () => {
    refreshRoutes().catch((error) => showMessage(error.message, true, 'route-status'));
  });
  $('route-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    try {
      await requestJson('routes', {
        method: 'POST',
        body: JSON.stringify({
          code: $('route-code').value,
          folder: $('route-folder').value,
          filename: $('route-filename').value,
          format: $('route-format').value,
          icloud: $('route-icloud').checked,
        }),
      });
      $('route-code').value = '';
      await refreshRoutes();
      showMessage('QR-Ablageregel wurde gespeichert.', false, 'route-status');
    } catch (error) {
      showMessage(error.message, true, 'route-status');
    }
  });
  await Promise.all([refreshFolderSelect('route-folder'), refreshRoutes()]);
}

async function initIcloudPage() {
  async function refreshIcloudStatus() {
    const status = await requestJson('icloud/status');
    showMessage(status.configured ? 'iCloud Drive ist verbunden.' : 'iCloud Drive ist noch nicht verbunden.', false, 'icloud-status-detail');
  }

  $('icloud-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const passwordInput = $('apple-password');
    try {
      const result = await requestJson('icloud/setup', {
        method: 'POST',
        body: JSON.stringify({
          apple_id: $('apple-id').value,
          password: passwordInput.value,
        }),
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
if (page === 'routes') initRoutesPage().catch((error) => showMessage(error.message, true, 'route-status'));
if (page === 'icloud') initIcloudPage().catch((error) => showMessage(error.message, true, 'icloud-status-detail'));
