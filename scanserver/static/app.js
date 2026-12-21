const basePath = document.documentElement.dataset.basePath || '';
const api = (path) => `${basePath}/api/${path}`;
const scannerList = document.getElementById('scanner-list');
const scanButton = document.getElementById('scan-button');
const preview = document.getElementById('scan-preview');
const manualSave = document.getElementById('manual-save');
let scanners = [];
let selectedScanner = '';
let currentScanId = '';

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function showMessage(message, isError = false, target = 'app-message') {
  const node = document.getElementById(target);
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

function renderScanners() {
  scannerList.replaceChildren();
  if (!scanners.length) {
    scannerList.append(element('p', 'muted', 'Keine Scanner gefunden. Prüfe, ob eSCL aktiviert ist.'));
    scanButton.disabled = true;
    return;
  }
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
  if (!scanners.some((item) => item.id === selectedScanner)) selectedScanner = scanners[0].id;
  const firstRadio = scannerList.querySelector('input');
  if (firstRadio && !scannerList.querySelector('input:checked')) firstRadio.checked = true;
  scanButton.disabled = false;
}

async function refreshDirectories() {
  const {directories} = await requestJson('directories');
  const folders = directories.length ? directories : ['Eingang'];
  for (const id of ['scan-folder', 'route-folder']) {
    const select = document.getElementById(id);
    const selected = select.value;
    select.replaceChildren(...folders.map((folder) => {
      const option = document.createElement('option');
      option.value = folder;
      option.textContent = folder;
      return option;
    }));
    if (folders.includes(selected)) select.value = selected;
  }
}

async function refreshRoutes() {
  const {routes} = await requestJson('routes');
  const list = document.getElementById('route-list');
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
    const qrDownload = document.createElement('a');
    qrDownload.href = qr.src;
    qrDownload.download = `scan-${safeFilePart(route.code)}.png`;
    qrDownload.title = 'QR-Code herunterladen';
    qrDownload.append(qr);
    const remove = element('button', 'link-button', 'Entfernen');
    remove.type = 'button';
    remove.addEventListener('click', async () => {
      try {
        await requestJson(`routes/${encodeURIComponent(route.id)}`, {method: 'DELETE'});
        await refreshRoutes();
      } catch (error) {
        showMessage(error.message, true);
      }
    });
    actions.append(qrDownload, remove);
    row.append(copy, actions);
    list.append(row);
  }
}

function safeFilePart(value) {
  return value.replace(/[^a-z0-9_-]+/gi, '-').replace(/^-+|-+$/g, '') || 'qr-code';
}

async function refreshStatus() {
  const status = await requestJson('status');
  const node = document.getElementById('connection-status');
  node.textContent = `${status.scanner_count} Scanner · ${status.icloud_configured ? 'iCloud verbunden' : 'iCloud optional'}`;
  document.getElementById('icloud-status').textContent = status.icloud_configured ? 'Verbunden' : 'Nicht verbunden';
}

async function discoverScanners() {
  const button = document.getElementById('discover-button');
  button.disabled = true;
  button.textContent = 'Suche läuft …';
  scannerList.replaceChildren(element('p', 'muted', 'Suche im lokalen Netzwerk nach eSCL-Scannern …'));
  try {
    const result = await requestJson('scanners/discover', {method: 'POST'});
    scanners = result.scanners;
    selectedScanner = scanners[0]?.id || '';
    renderScanners();
    showMessage(scanners.length ? `${scanners.length} Scanner gefunden.` : 'Es wurden keine Scanner gefunden.');
    await refreshStatus();
  } catch (error) {
    scannerList.replaceChildren(element('p', 'muted', error.message));
    showMessage(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = 'Scanner suchen';
  }
}

document.getElementById('manual-scanner-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = event.currentTarget.querySelector('button');
  const status = document.getElementById('scanner-manual-status');
  button.disabled = true;
  status.textContent = 'Prüfe eSCL-Verbindung …';
  status.classList.remove('error');
  try {
    const scanner = await requestJson('scanners/manual', {
      method: 'POST',
      body: JSON.stringify({
        host: document.getElementById('scanner-ip').value,
        port: document.getElementById('scanner-port').value,
        root: document.getElementById('scanner-root').value,
      }),
    });
    scanners = [...scanners.filter((item) => item.id !== scanner.id), scanner];
    selectedScanner = scanner.id;
    renderScanners();
    status.textContent = `Verbunden: ${scanner.name} (${scanner.base_url})`;
  } catch (error) {
    status.textContent = error.message;
    status.classList.add('error');
  } finally {
    button.disabled = false;
  }
});

async function startScan() {
  if (!selectedScanner) return;
  scanButton.disabled = true;
  preview.replaceChildren();
  preview.hidden = true;
  manualSave.hidden = true;
  showMessage('Scan läuft. Der Scanner kann für mehrere Seiten einige Zeit benötigen.', false, 'scan-status');
  try {
    const result = await requestJson('scan', {
      method: 'POST',
      body: JSON.stringify({
        scanner_id: selectedScanner,
        mode: document.getElementById('scan-mode').value,
        source: document.getElementById('scan-source').value,
        dpi: Number(document.getElementById('scan-dpi').value),
        color: document.getElementById('scan-color').value,
      }),
    });
    if (result.saved) {
      showMessage(`Automatisch gespeichert: ${result.saved.join(', ')}${result.icloud.length ? ' · iCloud-Synchronisierung abgeschlossen.' : ''}`, false, 'scan-status');
      await refreshDirectories();
      return;
    }
    if (result.error) {
      currentScanId = result.scan_id || '';
      throw new Error(result.qr_code ? `${result.error} Erkannter Code: ${result.qr_code}` : result.error);
    }
    currentScanId = result.scan_id;
    preview.replaceChildren(...result.page_urls.map((url, index) => {
      const image = document.createElement('img');
      image.src = `${url}?t=${Date.now()}`;
      image.alt = `Scan-Seite ${index + 1}`;
      return image;
    }));
    preview.hidden = false;
    manualSave.hidden = document.getElementById('scan-mode').value !== 'manual';
    showMessage(`${result.pages} Seite(n) gescannt.`, false, 'scan-status');
  } catch (error) {
    if (error.payload?.scan_id) {
      currentScanId = error.payload.scan_id;
      preview.replaceChildren(...(error.payload.page_urls || []).map((url, index) => {
        const image = document.createElement('img');
        image.src = `${url}?t=${Date.now()}`;
        image.alt = `Scan-Seite ${index + 1}`;
        return image;
      }));
      preview.hidden = false;
      manualSave.hidden = false;
    }
    showMessage(error.message, true, 'scan-status');
  } finally {
    scanButton.disabled = !scanners.length;
  }
}

document.getElementById('discover-button').addEventListener('click', discoverScanners);
scanButton.addEventListener('click', startScan);

document.getElementById('directory-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  try {
    const result = await requestJson('directories', {
      method: 'POST',
      body: JSON.stringify({path: document.getElementById('directory-path').value}),
    });
    document.getElementById('directory-path').value = '';
    await refreshDirectories();
    showMessage(`Ordner „${result.directory}“ wurde angelegt.`);
  } catch (error) {
    showMessage(error.message, true);
  }
});

document.getElementById('route-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  try {
    await requestJson('routes', {
      method: 'POST',
      body: JSON.stringify({
        code: document.getElementById('route-code').value,
        folder: document.getElementById('route-folder').value,
        filename: document.getElementById('route-filename').value,
        format: document.getElementById('route-format').value,
        icloud: document.getElementById('route-icloud').checked,
      }),
    });
    document.getElementById('route-code').value = '';
    await refreshRoutes();
    showMessage('QR-Ablageregel wurde angelegt. Den QR-Code kannst du rechts speichern oder drucken.');
  } catch (error) {
    showMessage(error.message, true);
  }
});

document.getElementById('save-button').addEventListener('click', async () => {
  if (!currentScanId) return;
  const button = document.getElementById('save-button');
  button.disabled = true;
  try {
    const result = await requestJson(`scans/${encodeURIComponent(currentScanId)}/save`, {
      method: 'POST',
      body: JSON.stringify({
        folder: document.getElementById('scan-folder').value,
        filename: document.getElementById('scan-filename').value,
        format: document.getElementById('scan-format').value,
        icloud: document.getElementById('scan-icloud').checked,
      }),
    });
    currentScanId = '';
    manualSave.hidden = true;
    showMessage(`Gespeichert: ${result.saved.join(', ')}${result.icloud.length ? ' · iCloud-Synchronisierung abgeschlossen.' : ''}`, false, 'scan-status');
    await refreshDirectories();
  } catch (error) {
    showMessage(error.message, true, 'scan-status');
  } finally {
    button.disabled = false;
  }
});

document.getElementById('icloud-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const passwordInput = document.getElementById('apple-password');
  try {
    const result = await requestJson('icloud/setup', {
      method: 'POST',
      body: JSON.stringify({
        apple_id: document.getElementById('apple-id').value,
        password: passwordInput.value,
      }),
    });
    passwordInput.value = '';
    if (result.needs_2fa) {
      document.getElementById('icloud-verify-form').hidden = false;
      showMessage(result.prompt);
    } else {
      showMessage('iCloud Drive ist verbunden.');
      await refreshStatus();
    }
  } catch (error) {
    passwordInput.value = '';
    showMessage(error.message, true);
  }
});

document.getElementById('icloud-verify-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  try {
    const result = await requestJson('icloud/verify', {
      method: 'POST',
      body: JSON.stringify({code: document.getElementById('apple-code').value}),
    });
    document.getElementById('apple-code').value = '';
    if (!result.needs_2fa) {
      document.getElementById('icloud-verify-form').hidden = true;
      showMessage('iCloud Drive ist verbunden.');
      await refreshStatus();
    } else {
      showMessage(result.prompt);
    }
  } catch (error) {
    showMessage(error.message, true);
  }
});

Promise.all([refreshDirectories(), refreshRoutes(), refreshStatus()]).catch((error) => {
  showMessage(`Initialisierung fehlgeschlagen: ${error.message}`, true);
});
