#!/usr/bin/env python3
"""Home Assistant ingress app for network scanning and QR-based filing."""

import io
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

import zxingcpp
from flask import Flask, jsonify, render_template, request, send_file
from PIL import Image, ImageChops, ImageStat
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from waitress import serve
from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(APP_DIR / "data"))).resolve()
SETTINGS_FILE = DATA_DIR / "settings.json"
RCLONE_CONFIG_FILE = DATA_DIR / "rclone.conf"
PENDING_SCAN_DIR = DATA_DIR / "pending_scans"
RCLONE_BINARY = os.environ.get("RCLONE_BINARY", "rclone")
SUPERVISOR_IP = os.environ.get("SUPERVISOR_IP", "172.30.32.2")
MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_SCAN_BYTES = 100 * 1024 * 1024
MAX_SCAN_PAGES = 100
MAX_BATCH_PAGES = 500
RCLONE_RC_ADDRESS = "http://127.0.0.1:5579/"

DATA_DIR.mkdir(parents=True, exist_ok=True)
PENDING_SCAN_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(
    __name__,
    static_folder=str(APP_DIR / "static"),
    template_folder=str(APP_DIR / "templates"),
)
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
app.logger.setLevel(logging.INFO)

storage_lock = threading.RLock()
scan_lock = threading.RLock()
icloud_lock = threading.RLock()
discovery_lock = threading.Lock()
rclone_lock = threading.Lock()
pending_scans = {}
manual_duplex_sessions = {}
pending_exports = {}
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
        raise ValueError("Der Ordnerpfad muss relativ zu „Scan Server“ in iCloud Drive sein.")
    normalized = normalized.rstrip("/")
    path = Path(normalized)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("Der Ordnerpfad ist ungültig.")
    return path


def safe_filename(value):
    name = Path(str(value or "").replace("\\", "/")).name
    name = re.sub(r"[\x00-\x1f<>:\"/\\|?*]+", "-", name).strip(" .-_")
    if not name:
        name = "Scan"
    return name[:100]


def list_directories():
    ensure_icloud_directory("")
    return list_icloud_directories()


def list_icloud_directories():
    output = run_rclone("lsf", icloud_remote_path(""), "--dirs-only", "--recursive")
    directories = set()
    for line in output.splitlines():
        directory = line.strip().rstrip("/")
        if directory:
            safe = safe_relative_path(directory)
            directories.add(safe.as_posix())
    return sorted(directories)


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


def scan_settings_xml(source, dpi, color, duplex=False):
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
    if duplex:
        ElementTree.SubElement(root, f"{{{scan}}}Duplex").text = "true"
    return b'<?xml version="1.0" encoding="UTF-8"?>' + ElementTree.tostring(
        root, encoding="utf-8"
    )


def perform_scan(scanner, source, dpi, color, duplex=False):
    status, _, headers = request_scanner(
        scanner_url(scanner, "ScanJobs"),
        method="POST",
        body=scan_settings_xml(source, dpi, color, duplex=duplex),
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


def parse_capabilities(xml):
    root = ElementTree.fromstring(xml)

    def descendants(local_name):
        return [element for element in root.iter() if element.tag.rsplit("}", 1)[-1] == local_name]

    def child_text(parent, local_name):
        for child in parent.iter():
            if child.tag.rsplit("}", 1)[-1] == local_name and child.text:
                return child.text.strip()
        return ""

    resolutions = sorted({
        int(value)
        for node in descendants("DiscreteResolution")
        if (value := child_text(node, "XResolution")).isdigit()
    })
    colors = sorted({
        node.text.strip()
        for node in descendants("ColorMode")
        if node.text and node.text.strip()
    })
    adf = bool(descendants("Adf"))
    platen = bool(descendants("Platen"))
    return {
        "make_and_model": next(
            (node.text.strip() for node in descendants("MakeAndModel") if node.text),
            "",
        ),
        "resolutions": resolutions or [150, 200, 300, 600],
        "color_modes": colors or ["RGB24", "Grayscale8", "BlackAndWhite1"],
        "has_adf": adf,
        "has_platen": platen,
        "adf_duplex": bool(descendants("AdfDuplexInputCaps")),
    }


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


def parse_scan_qr(text):
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("app") != "scanserver"
        or type(payload.get("version")) is not int
        or payload["version"] != 1
    ):
        return None
    folder_value = payload.get("folder")
    filename = payload.get("filename", "Scan")
    file_format = payload.get("format", "pdf")
    if not isinstance(folder_value, str) or not isinstance(filename, str) or not isinstance(file_format, str):
        raise ValueError("Der QR-Code enthält ungültige Ablageinformationen.")
    folder = safe_relative_path(folder_value)
    if file_format not in ("pdf", "pdf-single", "jpg", "png"):
        raise ValueError("Der QR-Code enthält ein nicht unterstütztes Dateiformat.")
    return {
        "folder": folder.as_posix(),
        "filename": safe_filename(payload.get("filename") or "Scan"),
        "format": file_format,
    }


def persist_pending_scan(scan_id, pages):
    clear_pending_export(scan_id)
    directory = PENDING_SCAN_DIR / scan_id
    directory.mkdir(parents=True, exist_ok=True)
    for index, content in enumerate(pages, start=1):
        target = directory / f"page-{index:04d}.jpg"
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(content)
        os.replace(temporary, target)
    for old_file in directory.glob("page-*.jpg"):
        if int(old_file.stem.split("-")[-1]) > len(pages):
            old_file.unlink()


def clear_pending_scan(scan_id):
    directory = PENDING_SCAN_DIR / scan_id
    if directory.exists():
        shutil.rmtree(directory)
    pending_scans.pop(scan_id, None)
    manual_duplex_sessions.pop(scan_id, None)
    pending_exports.pop(scan_id, None)


def clear_pending_export(scan_id):
    pending_exports.pop(scan_id, None)
    (PENDING_SCAN_DIR / scan_id / "export.json").unlink(missing_ok=True)


def persist_manual_duplex_state(scan_id, state):
    directory = PENDING_SCAN_DIR / scan_id
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "duplex.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temporary, target)


def persist_pending_export(scan_id, state):
    directory = PENDING_SCAN_DIR / scan_id
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "export.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temporary, target)


def restore_pending_scans():
    for directory in PENDING_SCAN_DIR.iterdir():
        if not directory.is_dir() or not re.fullmatch(r"[a-f0-9]{32}", directory.name):
            continue
        files = sorted(directory.glob("page-*.jpg"))
        if files and len(files) <= MAX_BATCH_PAGES:
            pending_scans[directory.name] = [path.read_bytes() for path in files]
            state_file = directory / "duplex.json"
            if state_file.is_file():
                try:
                    state = json.loads(state_file.read_text(encoding="utf-8"))
                    if (
                        isinstance(state, dict)
                        and isinstance(state.get("front_start"), int)
                        and isinstance(state.get("front_count"), int)
                        and state["front_count"] > 0
                        and state.get("mode", "manual") in ("manual", "auto")
                    ):
                        manual_duplex_sessions[directory.name] = state
                except (OSError, json.JSONDecodeError):
                    app.logger.exception("Duplex-Status für %s ist nicht lesbar.", directory.name)
            export_file = directory / "export.json"
            if export_file.is_file():
                try:
                    state = json.loads(export_file.read_text(encoding="utf-8"))
                    signature = state.get("signature") if isinstance(state, dict) else None
                    names = state.get("names") if isinstance(state, dict) else None
                    if (
                        isinstance(signature, list)
                        and len(signature) == 3
                        and all(isinstance(item, str) for item in signature)
                        and isinstance(names, list)
                        and names
                        and all(
                            isinstance(name, str)
                            and Path(name).name == name
                            and name not in ("", ".", "..")
                            for name in names
                        )
                    ):
                        pending_exports[directory.name] = {
                            "signature": tuple(signature),
                            "names": names,
                        }
                except (OSError, json.JSONDecodeError):
                    app.logger.exception("Export-Status für %s ist nicht lesbar.", directory.name)


restore_pending_scans()


def pending_scan_record(pages, scan_id=None):
    with scan_lock:
        if scan_id is None:
            scan_id = uuid.uuid4().hex
            pending_scans[scan_id] = []
        if scan_id not in pending_scans:
            raise ValueError("Diese Scan-Sitzung ist nicht mehr verfügbar.")
        if len(pending_scans[scan_id]) + len(pages) > MAX_BATCH_PAGES:
            raise ValueError("Ein Stapel darf höchstens 500 Seiten enthalten.")
        pending_scans[scan_id].extend(pages)
        persist_pending_scan(scan_id, pending_scans[scan_id])
    return scan_id


def reserve_output_path(output_dir, stem, extension, existing_names):
    base = safe_filename(stem)
    candidate_name = f"{base}.{extension}"
    index = 2
    while candidate_name.casefold() in existing_names:
        candidate_name = f"{base}-{index}.{extension}"
        index += 1
    existing_names.add(candidate_name.casefold())
    return output_dir / candidate_name


def export_scan(pages, filename, file_format, output_dir, existing_names, reserved_names=None):
    if file_format not in ("pdf", "pdf-single", "jpg", "png"):
        raise ValueError("Bitte PDF, einzelne PDFs, JPG oder PNG auswählen.")
    expected_files = 1 if file_format == "pdf" else len(pages)
    if reserved_names is not None and len(reserved_names) != expected_files:
        raise ValueError("Der gespeicherte Exportplan ist unvollständig.")
    stem = re.sub(r"\.(?:pdf|jpe?g|png)$", "", safe_filename(filename), flags=re.IGNORECASE)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_files = []

    def next_output_path(stem, extension):
        if reserved_names is None:
            return reserve_output_path(output_dir, stem, extension, existing_names)
        name = reserved_names[len(output_files)]
        if Path(name).name != name or Path(name).suffix.lower() != f".{extension}":
            raise ValueError("Der gespeicherte iCloud-Dateiname ist ungültig.")
        return output_dir / name

    if file_format == "pdf":
        target = next_output_path(stem, "pdf")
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
    elif file_format == "pdf-single":
        for index, content in enumerate(pages, start=1):
            target = next_output_path(f"{stem}-{index:03d}", "pdf")
            try:
                with target.open("wb") as stream:
                    pdf = canvas.Canvas(stream)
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
            target = next_output_path(page_stem, file_format)
            with Image.open(io.BytesIO(content)) as image:
                if file_format == "jpg":
                    image.convert("RGB").save(target, "JPEG", quality=94)
                else:
                    image.save(target, "PNG")
            output_files.append(target)
    return output_files


def detect_page_bounds(content):
    with Image.open(io.BytesIO(content)) as source:
        image = source.convert("RGB")
    width, height = image.size
    full_bounds = (0, 0, width, height)
    patch = max(2, min(32, min(width, height) // 100))
    corners = [
        ImageStat.Stat(image.crop((x, y, x + patch, y + patch))).mean[:3]
        for x, y in (
            (0, 0),
            (width - patch, 0),
            (0, height - patch),
            (width - patch, height - patch),
        )
    ]
    background = tuple(sum(color[channel] for color in corners) / len(corners) for channel in range(3))
    if any(
        sum((color[channel] - background[channel]) ** 2 for channel in range(3)) > 35**2
        for color in corners
    ) or sum(background) / 3 >= 235:
        return full_bounds
    background_image = Image.new("RGB", image.size, tuple(round(value) for value in background))
    difference = ImageChops.difference(image, background_image).convert("L")
    foreground = difference.point(lambda value: 255 if value > 55 else 0)
    bounds = foreground.getbbox()
    if bounds is None:
        return full_bounds
    left, top, right, bottom = bounds
    margins = (left, top, width - right, height - bottom)
    if (
        any(margin > dimension // 4 for margin, dimension in zip(margins, (width, height, width, height)))
        or all(margin < dimension // 100 for margin, dimension in zip(margins, (width, height, width, height)))
    ):
        return full_bounds
    return bounds


def crop_image_bytes(content, bounds):
    with Image.open(io.BytesIO(content)) as source:
        image = source.convert("RGB").crop(bounds)
    stream = io.BytesIO()
    image.save(stream, format="JPEG", quality=92)
    return stream.getvalue()


def rotate_image_bytes(content, degrees):
    if degrees not in (-90, 90, 180):
        raise ValueError("Drehung muss 90, -90 oder 180 Grad betragen.")
    with Image.open(io.BytesIO(content)) as source:
        image = source.convert("RGB").rotate(-degrees, expand=True)
    stream = io.BytesIO()
    image.save(stream, format="JPEG", quality=92)
    return stream.getvalue()


def icloud_is_configured():
    try:
        return RCLONE_CONFIG_FILE.is_file() and "[icloud]" in RCLONE_CONFIG_FILE.read_text(
            encoding="utf-8"
        )
    except OSError:
        app.logger.exception("Die iCloud-Konfiguration kann nicht gelesen werden.")
        return False


def icloud_remote_path(folder=""):
    if folder:
        relative = safe_relative_path(folder).as_posix()
        return f"icloud:Scan Server/{relative}"
    return "icloud:Scan Server"


def run_rclone(*arguments, timeout=120):
    if not icloud_is_configured():
        raise RuntimeError("Verbinde iCloud Drive, bevor du Ordner oder Scans verwaltest.")
    result = subprocess.run(
        [RCLONE_BINARY, *arguments, "--config", str(RCLONE_CONFIG_FILE)],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-300:]
        raise RuntimeError(f"iCloud Drive ist nicht erreichbar: {detail or 'rclone fehlgeschlagen'}")
    return result.stdout


def ensure_icloud_directory(folder):
    subprocess_args = ["mkdir", icloud_remote_path(folder)]
    run_rclone(*subprocess_args)


def list_icloud_files(folder):
    output = run_rclone("lsf", icloud_remote_path(folder), "--files-only")
    return {line.strip().casefold() for line in output.splitlines() if line.strip()}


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
    run_rclone(
        "copyto",
        str(filepath),
        remote_path,
        "--retries",
        "2",
        "--low-level-retries",
        "3",
        timeout=30 * 60,
    )
    return remote_path


def save_scan_to_icloud(scan_id, pages, folder, filename, file_format):
    if not icloud_is_configured():
        raise RuntimeError("iCloud Drive muss verbunden sein, bevor Scans gespeichert werden.")
    folder_path = safe_relative_path(str(folder))
    folder_name = folder_path.as_posix()
    ensure_icloud_directory(folder_name)
    signature = (
        folder_name,
        safe_filename(filename),
        file_format,
    )
    export_state = pending_exports.get(scan_id)
    if export_state and export_state["signature"] != signature:
        export_state = None
    with tempfile.TemporaryDirectory(prefix="scanserver-export-") as temporary:
        files = export_scan(
            pages,
            filename,
            file_format,
            temporary,
            list_icloud_files(folder_name) if export_state is None else set(),
            export_state["names"] if export_state else None,
        )
        if export_state is None:
            export_state = {"signature": signature, "names": [path.name for path in files]}
            pending_exports[scan_id] = export_state
            persist_pending_export(scan_id, {
                "signature": list(signature),
                "names": export_state["names"],
            })
        uploaded = [upload_to_icloud(path, folder_name) for path in files]
    return {
        "saved": [f"{folder_name}/{path.name}" for path in files],
        "icloud": uploaded,
    }


def destination_from_qr(code):
    if code.lstrip().startswith("{"):
        destination = parse_scan_qr(code)
        if destination is None:
            raise ValueError("Der QR-Code ist kein gültiges Scan-Server-Format.")
        return destination
    legacy_route = next(
        (item for item in read_settings()["routes"] if item.get("code") == code),
        None,
    )
    if legacy_route is None:
        raise ValueError(
            "QR-Code nicht erkannt. Verwende das Scan-Server-JSON-Format aus der QR-Ablage-Seite."
        )
    return {
        "folder": safe_relative_path(str(legacy_route.get("folder") or "")).as_posix(),
        "filename": safe_filename(legacy_route.get("filename") or "Scan"),
        "format": str(legacy_route.get("format") or "pdf"),
    }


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
        page_description="Lege Scan-Ordner direkt in iCloud Drive an.",
    )


@app.get("/routes")
def routes_page():
    return render_template(
        "routes.html",
        active_page="routes",
        base_path=ingress_base_path(),
        page_title="QR-Code-Format",
        page_description="Selbstbeschreibende QR-Codes ohne vorherige Serverkonfiguration.",
    )


@app.get("/icloud")
def icloud_page():
    return render_template(
        "icloud.html",
        active_page="icloud",
        base_path=ingress_base_path(),
        page_title="iCloud Drive",
        page_description="Verbinde iCloud Drive als erforderliches Speicherziel für Scans.",
    )


@app.get("/api/status")
def api_status():
    return jsonify({
        "icloud_configured": icloud_is_configured(),
        "scanner_count": len(discovered_scanners),
    })


@app.post("/api/scanners/discover")
def api_discover_scanners():
    try:
        found = discover_scanners()
    except Exception as exc:
        app.logger.exception("Die Scanner-Suche ist fehlgeschlagen.")
        return jsonify({"error": f"Scanner-Suche fehlgeschlagen: {exc}"}), 500
    for scanner in found:
        try:
            status, body, _ = request_scanner(
                scanner_url(scanner, "ScannerCapabilities"),
                timeout=5,
            )
            if 200 <= status < 300:
                scanner["capabilities"] = parse_capabilities(body)
        except (RuntimeError, ElementTree.ParseError):
            app.logger.info("Capabilities konnten für %s nicht geladen werden.", scanner["name"])
    with discovery_lock:
        discovered_scanners.clear()
        discovered_scanners.update({item["id"]: item for item in found})
    return jsonify({"scanners": found})


@app.get("/api/scanners")
def api_scanners():
    return jsonify({"scanners": list(discovered_scanners.values())})


@app.get("/api/scans")
def api_pending_scans():
    return jsonify({
        "sessions": [
            {
                "scan_id": scan_id,
                "pages": len(pages),
                "page_urls": scan_page_urls(scan_id),
                "duplex_pending": scan_id in manual_duplex_sessions,
                "mode": manual_duplex_sessions.get(scan_id, {}).get("mode", "manual"),
            }
            for scan_id, pages in pending_scans.items()
        ],
    })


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
            scanner["capabilities"] = parse_capabilities(body)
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
    duplex_mode = str(payload.get("duplex_mode") or "simplex")
    duplex_phase = str(payload.get("duplex_phase") or "front")
    session_id = str(payload.get("session_id") or "")
    if duplex_mode not in ("simplex", "adf", "manual"):
        return jsonify({"error": "Ungültiger Duplex-Modus."}), 400
    if duplex_mode == "manual" and duplex_phase not in ("front", "back"):
        return jsonify({"error": "Ungültiger Schritt beim manuellen Duplex-Scan."}), 400
    if mode == "auto" and not icloud_is_configured():
        return jsonify({"error": "Verbinde zuerst iCloud Drive, bevor du automatisch scannst."}), 409
    if duplex_mode == "adf" and source != "Feeder":
        return jsonify({"error": "Automatischer Duplex-Scan benötigt den Dokumenteneinzug."}), 400
    if mode == "auto" and session_id and not (
        duplex_mode == "manual" and duplex_phase == "back"
    ):
        return jsonify({"error": "Automatische QR-Ablage startet einen eigenen Scan-Stapel."}), 400
    if session_id and session_id not in pending_scans:
        return jsonify({"error": "Diese Scan-Sitzung ist nicht mehr verfügbar."}), 404
    if session_id in manual_duplex_sessions and not (
        duplex_mode == "manual" and duplex_phase == "back"
    ):
        return jsonify({"error": "Schließe zuerst den Rückseitenscan ab oder leere den Stapel."}), 409
    if duplex_mode == "manual" and source != "Feeder":
        return jsonify({"error": "Manueller Duplex-Scan benötigt den Dokumenteneinzug."}), 400
    scan_id = session_id or None
    try:
        dpi = int(payload.get("dpi", 300))
        color = str(payload.get("color", "RGB24"))

        if duplex_mode == "manual" and duplex_phase == "back":
            state = manual_duplex_sessions.get(session_id)
            if not state:
                return jsonify({"error": "Für diesen Stapel wartet kein Rückseitenscan."}), 409
            backs = perform_scan(scanner, source, dpi, color)
            session_pages = pending_scans[session_id]
            start = state["front_start"]
            front_count = state["front_count"]
            if len(backs) == front_count and start + front_count == len(session_pages):
                fronts = session_pages[start:start + front_count]
                reversed_backs = list(reversed(backs))
                interleaved = [
                    page
                    for pair in zip(fronts, reversed_backs)
                    for page in pair
                ]
                session_pages[start:] = interleaved
                persist_pending_scan(session_id, session_pages)
                manual_duplex_sessions.pop(session_id, None)
                (PENDING_SCAN_DIR / session_id / "duplex.json").unlink(missing_ok=True)
            else:
                pending_scan_record(backs, session_id)
                manual_duplex_sessions.pop(session_id, None)
                (PENDING_SCAN_DIR / session_id / "duplex.json").unlink(missing_ok=True)
                result = {
                    "warning": (
                        f"{front_count} Vorderseiten, aber {len(backs)} Rückseiten. "
                        "Die Seiten wurden angehängt; bitte Reihenfolge prüfen."
                    ),
                }
                if mode == "manual":
                    result.update({
                        "scan_id": session_id,
                        "pages": len(pending_scans[session_id]),
                        "page_urls": scan_page_urls(session_id),
                    })
                    return jsonify(result), 200
            if mode == "manual":
                return jsonify({
                    "scan_id": session_id,
                    "pages": len(pending_scans[session_id]),
                    "page_urls": scan_page_urls(session_id),
                    "duplex_complete": True,
                }), 200
            pages = pending_scans[session_id]
        else:
            pages = perform_scan(
                scanner,
                source,
                dpi,
                color,
                duplex=duplex_mode == "adf",
            )
            previous_count = len(pending_scans[session_id]) if session_id else 0
            scan_id = pending_scan_record(pages, scan_id)
            if duplex_mode == "manual":
                if duplex_phase != "front":
                    return jsonify({"error": "Ungültiger manueller Duplex-Schritt."}), 400
                manual_duplex_sessions[scan_id] = {
                    "front_start": previous_count,
                    "front_count": len(pages),
                    "mode": mode,
                }
                persist_manual_duplex_state(scan_id, manual_duplex_sessions[scan_id])
                return jsonify({
                    "scan_id": scan_id,
                    "pages": len(pending_scans[scan_id]),
                    "page_urls": scan_page_urls(scan_id),
                    "awaiting_back": True,
                    "instructions": (
                        "Vorderseiten gescannt. Drehe den Stapel entsprechend "
                        "der Papierführung und lege ihn für den Rückseitenscan ein."
                    ),
                }), 201

        if mode == "manual":
            return jsonify({
                "scan_id": scan_id,
                "pages": len(pending_scans[scan_id]),
                "page_urls": scan_page_urls(scan_id),
            }), 201

        code = decode_qr(pages)
        if not code:
            return jsonify({
                "error": "Auf den gescannten Seiten wurde kein QR-Code erkannt.",
                "scan_id": scan_id,
                "page_urls": scan_page_urls(scan_id),
            }), 422
        try:
            destination = destination_from_qr(code)
        except ValueError as exc:
            return jsonify({
                "error": str(exc),
                "scan_id": scan_id,
                "qr_code": code,
                "page_urls": scan_page_urls(scan_id),
            }), 422
        result = save_scan_to_icloud(
            scan_id,
            pending_scans[scan_id],
            destination["folder"],
            destination["filename"],
            destination["format"],
        )
        clear_pending_scan(scan_id)
        return jsonify({
            **result,
            "qr_code": code,
        }), 201
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        app.logger.warning("Scan fehlgeschlagen: %s", exc)
        response = {"error": str(exc)}
        if scan_id and scan_id in pending_scans:
            response.update({"scan_id": scan_id, "page_urls": scan_page_urls(scan_id)})
        return jsonify(response), 400


def scan_page_urls(scan_id):
    return [
        f"{ingress_base_path()}/api/scans/{scan_id}/pages/{index}"
        for index in range(len(pending_scans[scan_id]))
    ]


@app.get("/api/scans/<scan_id>/pages/<int:page>")
def api_scan_page(scan_id, page):
    pages = pending_scans.get(scan_id)
    if pages is None or page < 0 or page >= len(pages):
        return jsonify({"error": "Der Scan ist nicht mehr verfügbar."}), 404
    if request.args.get("crop") == "preview":
        bounds = detect_page_bounds(pages[page])
        content = crop_image_bytes(pages[page], bounds)
        return send_file(io.BytesIO(content), mimetype="image/jpeg")
    return send_file(io.BytesIO(pages[page]), mimetype="image/jpeg")


@app.delete("/api/scans/<scan_id>")
def api_clear_scan(scan_id):
    if scan_id not in pending_scans:
        return jsonify({"error": "Scan-Sitzung nicht gefunden."}), 404
    clear_pending_scan(scan_id)
    return jsonify({"cleared": True})


@app.post("/api/scans/<scan_id>/pages/<int:page>/rotate")
def api_rotate_scan_page(scan_id, page):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültige Drehung."}), 400
    pages = pending_scans.get(scan_id)
    if pages is None or page < 0 or page >= len(pages):
        return jsonify({"error": "Scan-Seite nicht gefunden."}), 404
    try:
        pages[page] = rotate_image_bytes(pages[page], int(payload.get("degrees", 90)))
        persist_pending_scan(scan_id, pages)
    except (ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"pages": len(pages), "page_urls": scan_page_urls(scan_id)})


@app.delete("/api/scans/<scan_id>/pages/<int:page>")
def api_delete_scan_page(scan_id, page):
    pages = pending_scans.get(scan_id)
    if pages is None or page < 0 or page >= len(pages):
        return jsonify({"error": "Scan-Seite nicht gefunden."}), 404
    pages.pop(page)
    if not pages:
        clear_pending_scan(scan_id)
        return jsonify({"pages": 0, "page_urls": []})
    persist_pending_scan(scan_id, pages)
    return jsonify({"pages": len(pages), "page_urls": scan_page_urls(scan_id)})


@app.post("/api/scans/<scan_id>/reorder")
def api_reorder_scan_pages(scan_id):
    payload = request.get_json(silent=True)
    pages = pending_scans.get(scan_id)
    if pages is None:
        return jsonify({"error": "Scan-Sitzung nicht gefunden."}), 404
    order = payload.get("order") if isinstance(payload, dict) else None
    if (
        not isinstance(order, list)
        or len(order) != len(pages)
        or any(not isinstance(index, int) for index in order)
        or sorted(order) != list(range(len(pages)))
    ):
        return jsonify({"error": "Ungültige Seitenreihenfolge."}), 400
    pending_scans[scan_id] = [pages[index] for index in order]
    persist_pending_scan(scan_id, pending_scans[scan_id])
    return jsonify({"pages": len(pending_scans[scan_id]), "page_urls": scan_page_urls(scan_id)})


@app.get("/api/scans/<scan_id>/crop-proposals")
def api_crop_proposals(scan_id):
    pages = pending_scans.get(scan_id)
    if pages is None:
        return jsonify({"error": "Scan-Sitzung nicht gefunden."}), 404
    proposals = []
    for index, content in enumerate(pages):
        bounds = detect_page_bounds(content)
        with Image.open(io.BytesIO(content)) as image:
            width, height = image.size
        proposals.append({
            "index": index,
            "detected": bounds != (0, 0, width, height),
            "bounds": bounds,
        })
    return jsonify({"proposals": proposals})


@app.post("/api/scans/<scan_id>/crop")
def api_crop_scan_pages(scan_id):
    payload = request.get_json(silent=True)
    pages = pending_scans.get(scan_id)
    if pages is None:
        return jsonify({"error": "Scan-Sitzung nicht gefunden."}), 404
    selected = payload.get("pages") if isinstance(payload, dict) else None
    if not isinstance(selected, list) or any(
        not isinstance(index, int) or index < 0 or index >= len(pages)
        for index in selected
    ):
        return jsonify({"error": "Ungültige Auswahl der zuzuschneidenden Seiten."}), 400
    for index in set(selected):
        pages[index] = crop_image_bytes(pages[index], detect_page_bounds(pages[index]))
    persist_pending_scan(scan_id, pages)
    return jsonify({"pages": len(pages), "page_urls": scan_page_urls(scan_id)})


@app.post("/api/scans/<scan_id>/save")
def api_save_scan(scan_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültige Speicher-Anfrage."}), 400
    pages = pending_scans.get(scan_id)
    if pages is None:
        return jsonify({"error": "Der Scan ist nicht mehr verfügbar."}), 404
    if scan_id in manual_duplex_sessions:
        return jsonify({"error": "Schließe zuerst den Rückseitenscan ab oder leere den Stapel."}), 409
    if not icloud_is_configured():
        return jsonify({"error": "Verbinde iCloud Drive, um den Scan zu speichern."}), 409
    try:
        folder = safe_relative_path(str(payload.get("folder") or ""))
        result = save_scan_to_icloud(
            scan_id,
            pages,
            folder,
            payload.get("filename"),
            str(payload.get("format") or "pdf"),
        )
        clear_pending_scan(scan_id)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        app.logger.exception("Der Scan konnte nicht gespeichert werden.")
        return jsonify({"error": str(exc)}), 502
    return jsonify(result)


@app.get("/api/directories")
def api_directories():
    if not icloud_is_configured():
        return jsonify({"error": "Verbinde iCloud Drive, um iCloud-Ordner anzuzeigen."}), 409
    try:
        return jsonify({"directories": list_directories()})
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        app.logger.exception("iCloud-Ordner konnten nicht geladen werden.")
        return jsonify({"error": str(exc)}), 502


@app.post("/api/directories")
def api_create_directory():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Ungültige Ordner-Anfrage."}), 400
    try:
        relative = safe_relative_path(str(payload.get("path") or ""))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not icloud_is_configured():
        return jsonify({"error": "Verbinde iCloud Drive, bevor du dort Ordner anlegst."}), 409
    try:
        ensure_icloud_directory(relative.as_posix())
        directories = list_directories()
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        app.logger.exception("Der iCloud-Ordner konnte nicht angelegt werden.")
        return jsonify({"error": str(exc)}), 502
    return jsonify({"directory": relative.as_posix(), "directories": directories}), 201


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
    if file_format not in ("pdf", "pdf-single", "jpg", "png"):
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
