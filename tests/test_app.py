import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scanserver"))
import app


class ScanServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.data = root / "data"
        self.scans = root / "scans"
        self.data.mkdir()
        self.scans.mkdir()
        self.patches = [
            patch.object(app, "DATA_DIR", self.data),
            patch.object(app, "SCAN_DIR", self.scans),
            patch.object(app, "SETTINGS_FILE", self.data / "settings.json"),
            patch.object(app, "RCLONE_CONFIG_FILE", self.data / "rclone.conf"),
        ]
        for item in self.patches:
            item.start()
        app.pending_scans.clear()
        app.discovered_scanners.clear()
        app.app.config.update(TESTING=True)
        self.client = app.app.test_client()
        self.environ = {"REMOTE_ADDR": app.SUPERVISOR_IP}

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_ingress_blocks_requests_not_forwarded_by_supervisor(self):
        response = self.client.get("/", environ_base={"REMOTE_ADDR": "192.0.2.10"})
        self.assertEqual(response.status_code, 403)

    def test_index_renders_app(self):
        response = self.client.get("/", environ_base=self.environ)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Scanner ausw\xc3\xa4hlen", response.data)
        self.assertIn(b'href="/directories"', response.data)
        self.assertIn(b'href="/routes"', response.data)
        self.assertIn(b'href="/icloud"', response.data)

    def test_features_render_as_separate_pages(self):
        pages = (
            ("/directories", b"Ordner\xc3\xbcbersicht"),
            ("/routes", b"QR-Code-Regel anlegen"),
            ("/icloud", b"iCloud Drive verbinden"),
        )
        for path, heading in pages:
            with self.subTest(path=path):
                response = self.client.get(path, environ_base=self.environ)
                self.assertEqual(response.status_code, 200)
                self.assertIn(heading, response.data)

    def test_rejects_directory_traversal(self):
        for path in ("../outside", "/outside", "C:\\outside"):
            response = self.client.post(
                "/api/directories",
                json={"path": path},
                environ_base=self.environ,
            )
            self.assertEqual(response.status_code, 400)
        self.assertFalse((self.scans.parent / "outside").exists())

    def test_creates_directory_and_qr_route(self):
        directory = self.client.post(
            "/api/directories",
            json={"path": "Rechnungen/2026"},
            environ_base=self.environ,
        )
        self.assertEqual(directory.status_code, 201)
        route = self.client.post(
            "/api/routes",
            json={
                "code": "INVOICE-2026",
                "folder": "Rechnungen/2026",
                "filename": "Rechnung",
                "format": "pdf",
                "icloud": False,
            },
            environ_base=self.environ,
        )
        self.assertEqual(route.status_code, 201)
        route_id = route.get_json()["route"]["id"]
        qr = self.client.get(
            f"/api/routes/{route_id}/qr.png",
            environ_base=self.environ,
        )
        self.assertEqual(qr.status_code, 200)
        self.assertEqual(qr.mimetype, "image/png")
        self.assertEqual(app.read_settings()["routes"][0]["code"], "INVOICE-2026")

    def test_rejects_duplicate_qr_code(self):
        payload = {"code": "SAME", "folder": "Eingang", "format": "pdf"}
        first = self.client.post("/api/routes", json=payload, environ_base=self.environ)
        second = self.client.post("/api/routes", json=payload, environ_base=self.environ)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)

    def test_manual_save_exports_multipage_pdf(self):
        from PIL import Image

        pages = []
        for color in ("red", "blue"):
            image = Image.new("RGB", (20, 30), color)
            stream = io.BytesIO()
            image.save(stream, "JPEG")
            pages.append(stream.getvalue())
        scan_id = app.pending_scan_record(pages)
        app.safe_relative_path("Eingang").mkdir(parents=True, exist_ok=True)
        response = self.client.post(
            f"/api/scans/{scan_id}/save",
            json={"folder": "Eingang", "filename": "Stapel", "format": "pdf"},
            environ_base=self.environ,
        )
        self.assertEqual(response.status_code, 200)
        saved = self.scans / response.get_json()["saved"][0]
        self.assertTrue(saved.is_file())
        self.assertEqual(saved.read_bytes()[:4], b"%PDF")
        self.assertNotIn(scan_id, app.pending_scans)

    def test_rejects_scan_for_unknown_scanner(self):
        response = self.client.post(
            "/api/scan",
            json={"scanner_id": "not-found", "mode": "manual"},
            environ_base=self.environ,
        )
        self.assertEqual(response.status_code, 404)

    def test_manual_scanner_rejects_public_ip(self):
        response = self.client.post(
            "/api/scanners/manual",
            json={"host": "8.8.8.8"},
            environ_base=self.environ,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("private LAN-IP", response.get_json()["error"])

    def test_manual_scanner_checks_capabilities_and_adds_device(self):
        with patch.object(
            app,
            "request_scanner",
            return_value=(200, b"<ScannerCapabilities/>", {}),
        ) as probe:
            response = self.client.post(
                "/api/scanners/manual",
                json={"host": "192.168.1.45", "root": "eSCL"},
                environ_base=self.environ,
            )
        self.assertEqual(response.status_code, 201)
        scanner = response.get_json()
        self.assertEqual(scanner["base_url"], "http://192.168.1.45:80")
        self.assertIn(scanner["id"], app.discovered_scanners)
        probe.assert_called_once()

    def test_scan_settings_reject_invalid_resolution(self):
        with self.assertRaises(ValueError):
            app.scan_settings_xml("Platen", 72, "RGB24")

    def test_auto_scan_without_qr_route_returns_recoverable_preview(self):
        import qrcode
        from PIL import Image

        stream = io.BytesIO()
        qrcode.make("UNMAPPED-QR").save(stream, format="PNG")
        scanner = {
            "id": "test-scanner",
            "name": "Test",
            "host": "192.168.1.10",
            "port": 80,
            "scheme": "http",
            "root": "eSCL",
            "base_url": "http://192.168.1.10",
        }
        app.discovered_scanners[scanner["id"]] = scanner
        with patch.object(app, "perform_scan", return_value=[stream.getvalue()]):
            response = self.client.post(
                "/api/scan",
                json={"scanner_id": scanner["id"], "mode": "auto"},
                environ_base=self.environ,
            )
        self.assertEqual(response.status_code, 422)
        result = response.get_json()
        self.assertEqual(result["qr_code"], "UNMAPPED-QR")
        self.assertEqual(len(result["page_urls"]), 1)
        self.assertIn(result["scan_id"], app.pending_scans)

    def test_auto_scan_uses_qr_route_to_save_document(self):
        import qrcode

        stream = io.BytesIO()
        qrcode.make("INVOICE-42").save(stream, format="PNG")
        scanner = {
            "id": "test-scanner",
            "name": "Test",
            "host": "192.168.1.10",
            "port": 80,
            "scheme": "http",
            "root": "eSCL",
            "base_url": "http://192.168.1.10",
        }
        app.discovered_scanners[scanner["id"]] = scanner
        app.write_settings({"routes": [{
            "id": "invoice",
            "code": "INVOICE-42",
            "folder": "Invoices",
            "filename": "Invoice",
            "format": "pdf",
            "icloud": False,
        }]})
        with patch.object(app, "perform_scan", return_value=[stream.getvalue()]):
            response = self.client.post(
                "/api/scan",
                json={"scanner_id": scanner["id"], "mode": "auto"},
                environ_base=self.environ,
            )
        self.assertEqual(response.status_code, 201)
        saved = self.scans / "Invoices" / "Invoice.pdf"
        self.assertTrue(saved.is_file())
        self.assertEqual(saved.read_bytes()[:4], b"%PDF")
        self.assertEqual(response.get_json()["qr_code"], "INVOICE-42")

    def test_i_cloud_setup_does_not_accept_empty_credentials(self):
        response = self.client.post(
            "/api/icloud/setup",
            json={"apple_id": "", "password": ""},
            environ_base=self.environ,
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
