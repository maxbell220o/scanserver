#!/usr/bin/env python3
"""Home Assistant ingress app for network scanning and QR-based filing."""

import io
import ipaddress
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

import qrcode
import zxingcpp
from flask import Flask, jsonify, render_template, request, send_file
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from waitress import serve
from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(APP_DIR / "data"))).resolve()
SCAN_DIR = Path(os.environ.get("SCAN_DIR", str(APP_DIR / "media"))).resolve()
SETTINGS_FILE = DATA_DIR / "settings.json"
RCLONE_CONFIG_FILE = DATA_DIR / "rclone.conf"
RCLONE_BINARY = os.environ.get("RCLONE_BINARY", "rclone")
SUPERVISOR_IP = os.environ.get("SUPERVISOR_IP", "172.30.32.2")
MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_SCAN_BYTES = 100 * 1024 * 1024
MAX_SCAN_PAGES = 100
RCLONE_RC_ADDRESS = "http://127.0.0.1:5579/"

DATA_DIR.mkdir(parents=True, exist_ok=True)
SCAN_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(
    __name__,
    static_folder=str(APP_DIR / "static"),
    template_folder=str(APP_DIR / "templates"),
)
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
app.logger.setLevel(logging.INFO)

storage_lock = threading.RLock()
icloud_lock = threading.RLock()
discovery_lock = threading.Lock()
rclone_lock = threading.Lock()
pending_scans = {}
discovered_scanners = {}
rclone_process = None
pending_icloud_auth = None


@app.before_request
def require_supervisor_ingress():
    if request.remote_addr != SUPERVISOR_IP:
        return jsonify({"error": "Nur über Home Assistant Ingress erreichbar."}), 403


def ingress_base_path():
    prefix = request.headers.get("X-Forwarded-Prefix") or request.headers.get(
        "X-Ingress-Path", ""
    )
    return prefix.rstrip("/")


def read_settings():
    with storage_lock:
        if not SETTINGS_FILE.exists():
            return {"routes": []}
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            app.logger.exception("Die Scan-Konfiguration kann nicht gelesen werden.")
            raise RuntimeError("Die gespeicherte Scan-Konfiguration ist nicht lesbar.") from exc
    if not isinstance(data, dict) or not isinstance(data.get("routes"), list):
        raise RuntimeError("Die gespeicherte Scan-Konfiguration hat ein ungültiges Format.")
    return data


def write_settings(settings):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary = SETTINGS_FILE.with_suffix(".tmp")
    with storage_lock:
        temporary.write_text(
            json.dumps(settings, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, SETTINGS_FILE)


def safe_relative_path(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Bitte einen Ordner angeben.")
    normalized = value.replace("\\", "/").strip()
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError("Der Ordnerpfad muss relativ zum Scan-Speicher sein.")
    normalized = normalized.rstrip("/")
    path = Path(normalized)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("Der Ordnerpfad ist ungültig.")
    target = (SCAN_DIR / path).resolve()
    if not target.is_relative_to(SCAN_DIR):
        raise ValueError("Der Ordner liegt außerhalb des Scan-Speichers.")
    return path


def safe_filename(value):
    name = Path(str(value or "").replace("\\", "/")).name
    name = re.sub(r"[\x00-\x1f<>:\"/\\|?*]+", "-", name).strip(" .-_")
    if not name:
        name = "Scan"
    return name[:100]


def list_directories():
    SCAN_DIR.mkdir(parents=True, exist_ok=True)
    return [
        path.relative_to(SCAN_DIR).as_posix()
        for path in sorted(SCAN_DIR.rglob("*"))
        if path.is_dir()
    ]


def parse_service(info, service_type, service_name):
    if not info:
        return None
    addresses = info.parsed_scoped_addresses()
    if not addresses:
        return None
    properties = {
        key.decode("utf-8", "ignore").lower(): value.decode("utf-8", "ignore")
        for key, value in (info.properties or {}).items()
        if isinstance(key, bytes) and isinstance(value, bytes)
    }
    secure = "_uscans." in service_type
    host = addresses[0]
    port = info.port
    scheme = "https" if secure else "http"
    uri_host = f"[{host}]" if ":" in host else host
    base_url = f"{scheme}://{uri_host}:{port}"
    root = properties.get("rs", "eSCL").strip("/")
    scanner_id = f"{host}:{port}:{scheme}"
    return {
        "id": scanner_id,
        "name": properties.get("ty") or info.server.rstrip(".") or service_name,
        "host": host,
        "port": port,
        "scheme": scheme,
        "root": root or "eSCL",
        "base_url": base_url,
    }


class ScannerListener(ServiceListener):
    def __init__(self):
        self.items = {}

    def add_service(self, zeroconf, service_type, name):
        info = zeroconf.get_service_info(service_type, name, timeout=1500)
        item = parse_service(info, service_type, name)
        if item:
            self.items[item["id"]] = item

    def update_service(self, zeroconf, service_type, name):
        self.add_service(zeroconf, service_type, name)

    def remove_service(self, zeroconf, service_type, name):
        return


def discover_scanners(duration=4):
    listener = ScannerListener()
    zc = Zeroconf()
    browsers = [
        ServiceBrowser(zc, "_uscan._tcp.local.", listener),
        ServiceBrowser(zc, "_uscans._tcp.local.", listener),
    ]
    try:
        time.sleep(max(1, min(int(duration), 10)))
    finally:
        for browser in browsers:
            browser.cancel()
        zc.close()
    by_host = {}
    for scanner in listener.items.values():
        previous = by_host.get(scanner["host"])
        if previous is None or scanner["scheme"] == "https":
            by_host[scanner["host"]] = scanner
    return sorted(by_host.values(), key=lambda item: item["name"].casefold())


def scanner_url(scanner, suffix):
    root = scanner["root"].strip("/")
    return f'{scanner["base_url"]}/{quote(root, safe="/")}/{suffix.lstrip("/")}'


def manual_scanner_candidates(host, port):
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError as exc:
        raise ValueError("Bitte eine gültige IPv4- oder IPv6-Adresse eingeben.") from exc
    if (
        not (address.is_private or address.is_link_local)
        or address.is_loopback
        or address.is_multicast
        or address.is_unspecified
    ):
        raise ValueError("Der Scanner muss eine private LAN-IP-Adresse haben.")
    if port:
        ports = (port,)
    else:
        ports = (80, 443, 8443, 8080)
    schemes = {80: "http", 443: "https", 8443: "https", 8080: "http"}
    candidates = []
    uri_host = f"[{address}]" if address.version == 6 else str(address)
    for candidate_port in ports:
        preferred = schemes.get(candidate_port, "http")
        for scheme in (preferred, "https" if preferred == "http" else "http"):
            candidates.append((scheme, candidate_port, uri_host))
    return candidates


def request_scanner(url, method="GET", body=None, content_type=None, timeout=120):
    headers = {"User-Agent": "ScanServer/0.1"}
    if content_type:
        headers["Content-Type"] = content_type
    req = Request(url, data=body, headers=headers, method=method)
    context = None
    if urlsplit(url).scheme == "https":
        import ssl

        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    try:
        with urlopen(req, timeout=timeout, context=context) as response:
            return response.status, response.read(), response.headers
    except HTTPError as exc:
        return exc.code, exc.read(), exc.headers
    except (OSError, URLError) as exc:
        raise RuntimeError("Der Scanner ist nicht erreichbar.") from exc


def scan_settings_xml(source, dpi, color):
    if source not in ("Platen", "Feeder"):
        raise ValueError("Ungültige Scanquelle.")
    if dpi not in (150, 200, 300, 600):
        raise ValueError("Ungültige Scan-Auflösung.")
    if color not in ("RGB24", "Grayscale8", "BlackAndWhite1"):
        raise ValueError("Ungültiger Farbmodus.")
    pwg = "http://www.pwg.org/schemas/2010/12/sm"
    scan = "http://schemas.hp.com/imaging/escl/2011/05/03"
    root = ElementTree.Element(f"{{{scan}}}ScanSettings")
    root.set("xmlns:pwg", pwg)
    root.set("xmlns:scan", scan)
    for tag, text in (
        (f"{{{pwg}}}Version", "2.6"),
        (f"{{{scan}}}Intent", "TextAndGraphic"),
    ):
        ElementTree.SubElement(root, tag).text = text
    regions = ElementTree.SubElement(root, f"{{{pwg}}}ScanRegions")
    regions.set(f"{{{pwg}}}MustHonor", "false")
    region = ElementTree.SubElement(regions, f"{{{pwg}}}ScanRegion")
    for tag, text in (
        ("Height", "3508"),
        ("Width", "2480"),
        ("XOffset", "0"),
        ("YOffset", "0"),
        ("ContentRegionUnits", "escl:ThreeHundredthsOfInches"),
    ):
        ElementTree.SubElement(region, f"{{{pwg}}}{tag}").text = text
    for tag, text in (
        (f"{{{pwg}}}InputSource", source),
        (f"{{{scan}}}ColorMode", color),
        (f"{{{scan}}}DocumentFormatExt", "image/jpeg"),
        (f"{{{scan}}}XResolution", str(dpi)),
        (f"{{{scan}}}YResolution", str(dpi)),
    ):
        ElementTree.SubElement(root, tag).text = text
    return b'<?xml version="1.0" encoding="UTF-8"?>' + ElementTree.tostring(
        root, encoding="utf-8"
    )


def perform_scan(scanner, source, dpi, color):
    status, _, headers = request_scanner(
        scanner_url(scanner, "ScanJobs"),
        method="POST",
        body=scan_settings_xml(source, dpi, color),
        content_type="text/xml",
    )
    if status < 200 or status >= 300:
        raise RuntimeError(f"Der Scanner hat den Scan-Auftrag abgelehnt (HTTP {status}).")
    location = headers.get("Location")
    if not location:
        raise RuntimeError("Der Scanner hat keine Job-Adresse zurückgegeben.")
    job_url = urljoin(scanner["base_url"] + "/", location)
    if urlsplit(job_url).netloc != urlsplit(scanner["base_url"]).netloc:
        raise RuntimeError("Der Scanner hat eine ungültige Job-Adresse zurückgegeben.")
    pages = []
    total_bytes = 0
    deadline = time.monotonic() + 180
    while len(pages) < MAX_SCAN_PAGES and time.monotonic() < deadline:
        status, content, _ = request_scanner(
            job_url.rstrip("/") + "/NextDocument",
            timeout=30,
        )
        if status == 404:
            break
        if status == 503:
            time.sleep(1)
            continue
        if status < 200 or status >= 300:
            raise RuntimeError(f"Seite konnte nicht geladen werden (HTTP {status}).")
        total_bytes += len(content)
        if total_bytes > MAX_SCAN_BYTES:
            raise RuntimeError("Der Scan überschreitet die maximale Größe von 100 MB.")
        if not content:
            break
        pages.append(content)
    if not pages:
        raise RuntimeError("Der Scanner hat keine Seiten geliefert.")
    if len(pages) >= MAX_SCAN_PAGES:
        raise RuntimeError("Der Scan wurde nach 100 Seiten aus Sicherheitsgründen beendet.")
    return pages


def decode_qr(pages):
    for index, content in enumerate(pages):
        try:
            with Image.open(io.BytesIO(content)) as image:
                results = zxingcpp.read_barcodes(image)
        except Exception as exc:
            app.logger.warning("QR-Erkennung auf Seite %s fehlgeschlagen: %s", index + 1, exc)
            continue
        for result in results:
            if result.text and result.format == zxingcpp.BarcodeFormat.QRCode:
                return result.text.strip()
    return None


def pending_scan_record(pages):
    scan_id = uuid.uuid4().hex
    pending_scans[scan_id] = pages
    return scan_id


def reserve_output_path(folder, stem, extension):
    target_dir = (SCAN_DIR / folder).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    base = safe_filename(stem)
    candidate = target_dir / f"{base}.{extension}"
    index = 2
    while candidate.exists():
        candidate = target_dir / f"{base}-{index}.{extension}"
        index += 1
    return candidate


def export_scan(pages, folder, filename, file_format):
    folder_path = (
        folder
        if isinstance(folder, Path)
        else safe_relative_path(folder) if folder else Path()
    )
    if file_format not in ("pdf", "jpg", "png"):
        raise ValueError("Bitte PDF, JPG oder PNG als Dateiformat auswählen.")
    stem = re.sub(r"\.(?:pdf|jpe?g|png)$", "", safe_filename(filename), flags=re.IGNORECASE)
    output_files = []
    if file_format == "pdf":
        target = reserve_output_path(folder_path, stem, "pdf")
        try:
            with target.open("wb") as stream:
                pdf = canvas.Canvas(stream)
                for content in pages:
                    with Image.open(io.BytesIO(content)) as image:
                        image = image.convert("RGB")
                        width, height = image.size
                        pdf.setPageSize((width, height))
                        pdf.drawImage(ImageReader(image), 0, 0, width, height)
                        pdf.showPage()
                pdf.save()
        except Exception:
            target.unlink(missing_ok=True)
            raise
        output_files.append(target)
    else:
        for index, content in enumerate(pages, start=1):
            page_stem = stem if len(pages) == 1 else f"{stem}-{index:03d}"
            target = reserve_output_path(folder_path, page_stem, file_format)
            with Image.open(io.BytesIO(content)) as image:
                if file_format == "jpg":
                    image.convert("RGB").save(target, "JPEG", quality=94)
                else:
                    image.save(target, "PNG")
            output_files.append(target)
    return output_files


def icloud_is_configured():
    try:
        return RCLONE_CONFIG_FILE.is_file() and "[icloud]" in RCLONE_CONFIG_FILE.read_text(
            encoding="utf-8"
        )
    except OSError:
        app.logger.exception("Die iCloud-Konfiguration kann nicht gelesen werden.")
        return False


def ensure_rclone_rc():
    global rclone_process
    with rclone_lock:
        if rclone_process is None or rclone_process.poll() is not None:
            rclone_process = subprocess.Popen(
                [
                    RCLONE_BINARY,
                    "rcd",
                    "--rc-addr",
                    "127.0.0.1:5579",
                    "--rc-no-auth",
                    "--config",
                    str(RCLONE_CONFIG_FILE),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if rclone_process.poll() is not None:
                raise RuntimeError("Der iCloud-Verbindungsdienst konnte nicht gestartet werden.")
            try:
                request_data = Request(
                    RCLONE_RC_ADDRESS + "rc/noop",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                )
                with urlopen(request_data, timeout=1):
                    return
            except (OSError, URLError):
                time.sleep(0.1)
        raise RuntimeError("Der iCloud-Verbindungsdienst antwortet nicht.")


def rclone_rc_call(endpoint, payload):
    ensure_rclone_rc()
    try:
        req = Request(
            RCLONE_RC_ADDRESS + endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req, timeout=120) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error", "")
        except (json.JSONDecodeError, AttributeError):
            detail = ""
        raise RuntimeError(detail or "Die iCloud-Anmeldung ist fehlgeschlagen.") from exc
    except (OSError, URLError, json.JSONDecodeError) as exc:
        raise RuntimeError("Der iCloud-Verbindungsdienst ist nicht erreichbar.") from exc


def configure_icloud(action, apple_id, password, state=None, code=None):
    payload = {
        "name": "icloud",
        "parameters": {
            "service": "drive",
            "apple_id": apple_id,
            "password": password,
        },
        "opt": {"nonInteractive": True},
    }
    if action == "create":
        payload["type"] = "iclouddrive"
    else:
        payload["opt"].update({"continue": True, "state": state, "result": code})
    try:
        try:
            result = rclone_rc_call(f"config/{action}", payload)
        except RuntimeError as exc:
            detail = str(exc)
            for secret in (apple_id, password):
                if secret:
                    detail = detail.replace(secret, "[geschützt]")
            raise RuntimeError(detail) from exc
    finally:
        if RCLONE_CONFIG_FILE.exists():
            RCLONE_CONFIG_FILE.chmod(0o600)
    auth_state = result.get("State")
    if auth_state:
        return {
            "needs_2fa": True,
            "state": auth_state,
            "prompt": (result.get("Option") or {}).get("Help")
            or "Gib den von Apple gesendeten Bestätigungscode ein.",
        }
    if result.get("Error"):
        detail = str(result["Error"])
        for secret in (apple_id, password):
            if secret:
                detail = detail.replace(secret, "[geschützt]")
        raise RuntimeError(detail)
    if not icloud_is_configured():
        raise RuntimeError("Rclone hat keine iCloud-Konfiguration gespeichert.")
    RCLONE_CONFIG_FILE.chmod(0o600)
    return {"needs_2fa": False}


def upload_to_icloud(filepath, folder):
    if not icloud_is_configured():
        raise RuntimeError("iCloud Drive ist noch nicht verbunden.")
    remote_folder = "/".join(part for part in ("Scan Server", folder) if part)
    remote_path = f"icloud:{remote_folder}/{filepath.name}"
    result = subprocess.run(
        [
            RCLONE_BINARY,
            "copyto",
            str(filepath),
            remote_path,
            "--config",
            str(RCLONE_CONFIG_FILE),
            "--retries",
            "2",
            "--low-level-retries",
            "3",
        ],
        capture_output=True,
        text=True,
        timeout=30 * 60,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-300:]
        raise RuntimeError(f"iCloud-Upload fehlgeschlagen: {detail or 'unbekannter Fehler'}")
    return remote_path


@app.get("/")
def index():
    return render_template(
        "index.html",
        active_page="scan",
        base_path=ingress_base_path(),
        page_title="Scannen",
        page_description="Scanner auswählen und Dokumente manuell oder per QR-Code ablegen.",
    )


@app.get("/directories")
def directories_page():
    return render_template(
        "directories.html",
        active_page="directories",
        base_path=ingress_base_path(),
        page_title="Ordner",
        page_description="Lege die Ziele für deine Scan-Dateien an.",
    )


@app.get("/routes")
def routes_page():
    return render_template(
        "routes.html",
        active_page="routes",
        base_path=ingress_base_path(),
        page_title="QR-Ablage",
        page_description="Ordne QR-Codes automatisch Ordnern und Dateiformaten zu.",
    )


@app.get("/icloud")
def icloud_page():
    return render_template(
        "icloud.html",
        active_page="icloud",
        base_path=ingress_base_path(),
        page_title="iCloud Drive",
        page_description="Verbinde iCloud, um fertige Scans zusätzlich dort abzulegen.",
    )


@app.get("/api/status")
def api_status():
    return jsonify({
        "icloud_configured": icloud_is_configured(),
        "scanner_count": len(discovered_scanners),
        "directories": list_directories(),
    })


@app.post("/api/scanners/discover")
def api_discover_scanners():
    try:
        found = discover_scanners()
    except Exception as exc:
        app.logger.exception("Die Scanner-Suche ist fehlgeschlagen.")
        return jsonify({"error": f"Scanner-Suche fehlgeschlagen: {exc}"}), 500
    with discovery_lock:
        discovered_scanners.clear()
        discovered_scanners.update({item["id"]: item for item in found})
    return jsonify({"scanners": found})


@app.get("/api/scanners")
def api_scanners():
    return jsonify({"scanners": list(discovered_scanners.values())})


@app.post("/api/scanners/manual")
def api_add_manual_scanner():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültige Scanner-Adresse."}), 400
    host = str(payload.get("host") or "").strip()
    root = str(payload.get("root") or "eSCL").strip("/")
    if not root or any(part in (".", "..") for part in root.split("/")):
        return jsonify({"error": "Der eSCL-Pfad ist ungültig."}), 400
    try:
        port_text = str(payload.get("port") or "").strip()
        port = int(port_text) if port_text else None
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("Der Port muss zwischen 1 und 65535 liegen.")
        candidates = manual_scanner_candidates(host, port)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    for scheme, candidate_port, uri_host in candidates:
        base_url = f"{scheme}://{uri_host}:{candidate_port}"
        scanner = {
            "id": f"{host}:{candidate_port}:{scheme}",
            "name": f"Scanner {host}",
            "host": host,
            "port": candidate_port,
            "scheme": scheme,
            "root": root,
            "base_url": base_url,
        }
        try:
            status, body, _ = request_scanner(
                scanner_url(scanner, "ScannerCapabilities"),
                timeout=5,
            )
        except RuntimeError:
            continue
        if status < 200 or status >= 300:
            continue
        try:
            ElementTree.fromstring(body)
        except ElementTree.ParseError:
            continue
        with discovery_lock:
            discovered_scanners[scanner["id"]] = scanner
        return jsonify(scanner), 201
    return jsonify({
        "error": (
            "Kein eSCL-Endpunkt gefunden. Prüfe IP-Adresse, Port und eSCL-Pfad "
            "(üblich: eSCL)."
        ),
    }), 400


@app.post("/api/scan")
def api_scan():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültige Scan-Anfrage."}), 400
    scanner_id = str(payload.get("scanner_id") or "")
    scanner = discovered_scanners.get(scanner_id)
    if not scanner:
        return jsonify({"error": "Scanner nicht gefunden. Bitte erneut suchen."}), 404
    mode = payload.get("mode", "manual")
    if mode not in ("manual", "auto"):
        return jsonify({"error": "Ungültiger Scan-Modus."}), 400
    source = "Feeder" if payload.get("source") == "Feeder" else "Platen"
    try:
        dpi = int(payload.get("dpi", 300))
        pages = perform_scan(scanner, source, dpi, str(payload.get("color", "RGB24")))
        scan_id = pending_scan_record(pages)
        page_urls = [
            f"{ingress_base_path()}/api/scans/{scan_id}/pages/{index}"
            for index in range(len(pages))
        ]
        if mode == "manual":
            return jsonify({
                "scan_id": scan_id,
                "pages": len(pages),
                "page_urls": page_urls,
            }), 201

        code = decode_qr(pages)
        if not code:
            return jsonify({
                "error": "Auf den gescannten Seiten wurde kein QR-Code erkannt.",
                "scan_id": scan_id,
                "page_urls": page_urls,
            }), 422
        settings = read_settings()
        route = next(
            (item for item in settings["routes"] if item.get("code") == code),
            None,
        )
        if not route:
            return jsonify({
                "error": f"Für den QR-Code „{code}“ ist keine Ablageregel eingerichtet.",
                "scan_id": scan_id,
                "qr_code": code,
                "page_urls": page_urls,
            }), 422
        files = export_scan(
            pages,
            route["folder"],
            route.get("filename") or "Scan",
            route["format"],
        )
        uploaded = []
        if route.get("icloud"):
            for path in files:
                uploaded.append(upload_to_icloud(path, route["folder"]))
        pending_scans.pop(scan_id, None)
        return jsonify({
            "saved": [path.relative_to(SCAN_DIR).as_posix() for path in files],
            "qr_code": code,
            "icloud": uploaded,
        }), 201
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        app.logger.warning("Scan fehlgeschlagen: %s", exc)
        return jsonify({"error": str(exc)}), 400


@app.get("/api/scans/<scan_id>/pages/<int:page>")
def api_scan_page(scan_id, page):
    pages = pending_scans.get(scan_id)
    if pages is None or page < 0 or page >= len(pages):
        return jsonify({"error": "Der Scan ist nicht mehr verfügbar."}), 404
    return send_file(io.BytesIO(pages[page]), mimetype="image/jpeg")


@app.post("/api/scans/<scan_id>/save")
def api_save_scan(scan_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültige Speicher-Anfrage."}), 400
    pages = pending_scans.get(scan_id)
    if pages is None:
        return jsonify({"error": "Der Scan ist nicht mehr verfügbar."}), 404
    try:
        folder = safe_relative_path(str(payload.get("folder") or ""))
        files = export_scan(
            pages,
            folder,
            payload.get("filename"),
            str(payload.get("format") or "pdf"),
        )
        uploaded = []
        if payload.get("icloud"):
            for path in files:
                uploaded.append(upload_to_icloud(path, folder.as_posix()))
        pending_scans.pop(scan_id, None)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        app.logger.exception("Der Scan konnte nicht gespeichert werden.")
        return jsonify({"error": str(exc)}), 400
    return jsonify({
        "saved": [path.relative_to(SCAN_DIR).as_posix() for path in files],
        "icloud": uploaded,
    })


@app.get("/api/directories")
def api_directories():
    return jsonify({"directories": list_directories()})


@app.post("/api/directories")
def api_create_directory():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültige Ordner-Anfrage."}), 400
    try:
        relative = safe_relative_path(str(payload.get("path") or ""))
        (SCAN_DIR / relative).mkdir(parents=True, exist_ok=True)
    except (ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"directory": relative.as_posix(), "directories": list_directories()}), 201


@app.get("/api/routes")
def api_routes():
    return jsonify({"routes": read_settings()["routes"]})


@app.post("/api/routes")
def api_create_route():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültige QR-Ablageregel."}), 400
    code = str(payload.get("code") or "").strip()
    if not code or len(code) > 512:
        return jsonify({"error": "Der QR-Code muss zwischen 1 und 512 Zeichen enthalten."}), 400
    try:
        folder = safe_relative_path(str(payload.get("folder") or ""))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    file_format = str(payload.get("format") or "pdf")
    if file_format not in ("pdf", "jpg", "png"):
        return jsonify({"error": "Ungültiges Dateiformat."}), 400
    settings = read_settings()
    routes = settings["routes"]
    if any(item.get("code") == code for item in routes):
        return jsonify({"error": "Für diesen QR-Code gibt es bereits eine Ablageregel."}), 409
    route = {
        "id": uuid.uuid4().hex,
        "code": code,
        "folder": folder.as_posix(),
        "filename": safe_filename(payload.get("filename") or "Scan"),
        "format": file_format,
        "icloud": bool(payload.get("icloud")),
    }
    routes.append(route)
    write_settings(settings)
    return jsonify({"route": route, "routes": routes}), 201


@app.delete("/api/routes/<route_id>")
def api_delete_route(route_id):
    settings = read_settings()
    updated = [item for item in settings["routes"] if item.get("id") != route_id]
    if len(updated) == len(settings["routes"]):
        return jsonify({"error": "Ablageregel nicht gefunden."}), 404
    settings["routes"] = updated
    write_settings(settings)
    return jsonify({"routes": updated})


@app.get("/api/routes/<route_id>/qr.png")
def api_route_qr(route_id):
    route = next(
        (item for item in read_settings()["routes"] if item.get("id") == route_id),
        None,
    )
    if not route:
        return jsonify({"error": "Ablageregel nicht gefunden."}), 404
    image = qrcode.make(route["code"])
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    stream.seek(0)
    return send_file(stream, mimetype="image/png", download_name="scan-qr.png")


@app.get("/api/icloud/status")
def api_icloud_status():
    return jsonify({
        "configured": icloud_is_configured(),
        "pending": pending_icloud_auth is not None,
    })


@app.post("/api/icloud/setup")
def api_icloud_setup():
    global pending_icloud_auth
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültige Anmeldedaten."}), 400
    apple_id = str(payload.get("apple_id") or "").strip()
    password = str(payload.get("password") or "")
    if not apple_id or not password:
        return jsonify({"error": "Apple-ID und Passwort müssen angegeben werden."}), 400
    with icloud_lock:
        try:
            RCLONE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            result = configure_icloud("create", apple_id, password)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            app.logger.error("Die iCloud-Anmeldung ist fehlgeschlagen: %s", exc)
            return jsonify({"error": str(exc)}), 400
        pending_icloud_auth = (
            {"apple_id": apple_id, "password": password, "state": result["state"]}
            if result["needs_2fa"]
            else None
        )
    return jsonify(result)


@app.post("/api/icloud/verify")
def api_icloud_verify():
    global pending_icloud_auth
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültiger Bestätigungscode."}), 400
    code = str(payload.get("code") or "").strip()
    if not re.fullmatch(r"(?:\d{4,8}|sms)", code, flags=re.IGNORECASE):
        return jsonify({"error": "Gib den Apple-Code ein oder „sms“ ein."}), 400
    with icloud_lock:
        if not pending_icloud_auth:
            return jsonify({"error": "Bitte starte die iCloud-Anmeldung erneut."}), 400
        try:
            result = configure_icloud(
                "update",
                pending_icloud_auth["apple_id"],
                pending_icloud_auth["password"],
                pending_icloud_auth["state"],
                code.lower() if code.lower() == "sms" else code,
            )
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            app.logger.error("Die iCloud-Bestätigung ist fehlgeschlagen: %s", exc)
            return jsonify({"error": str(exc)}), 400
        if result["needs_2fa"]:
            pending_icloud_auth["state"] = result["state"]
        else:
            pending_icloud_auth = None
    return jsonify(result)


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"error": "Die Anfrage ist zu groß."}), 413


if __name__ == "__main__":
    serve(app, host="0.0.0.0", port=5000, threads=8)
