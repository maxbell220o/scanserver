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
        self.data.mkdir()
        self.cloud_files = {}
        self.upload_paths = []

        def upload(filepath, folder):
            filepath = Path(filepath)
            self.upload_paths.append(filepath)
            self.cloud_files[f"{folder}/{filepath.name}"] = filepath.read_bytes()
            return f"icloud:Scan Server/{folder}/{filepath.name}"

        def listed_files(folder):
            prefix = f"{folder}/"
            return {
                filename[len(prefix):].casefold()
                for filename in self.cloud_files
                if filename.startswith(prefix)
            }

        self.patches = [
            patch.object(app, "DATA_DIR", self.data),
            patch.object(app, "SETTINGS_FILE", self.data / "settings.json"),
            patch.object(app, "RCLONE_CONFIG_FILE", self.data / "rclone.conf"),
            patch.object(app, "PENDING_SCAN_DIR", self.data / "pending_scans"),
            patch.object(app, "ensure_icloud_directory"),
            patch.object(app, "list_icloud_directories", return_value=[]),
            patch.object(app, "list_icloud_files", side_effect=listed_files),
            patch.object(app, "upload_to_icloud", side_effect=upload),
        ]
        for item in self.patches:
            item.start()
        app.pending_scans.clear()
        app.manual_duplex_sessions.clear()
        app.pending_exports.clear()
        app.discovered_scanners.clear()
        app.app.config.update(TESTING=True)
        self.client = app.app.test_client()
        self.environ = {"REMOTE_ADDR": app.SUPERVISOR_IP}

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    @staticmethod
    def make_page(color):
        from PIL import Image

        image = Image.new("RGB", (20, 30), color)
        stream = io.BytesIO()
        image.save(stream, "JPEG")
        return stream.getvalue()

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
        self.assertIn(b'class="panel scan-panel"', response.data)
        self.assertIn(b"Speicherung nur in iCloud", response.data)

    def test_features_render_as_separate_pages(self):
        pages = (
            ("/directories", b"Vorhandene Ordner"),
            ("/routes", b"Selbstbeschreibender QR-Code"),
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

    def test_creates_directory_and_legacy_qr_route_without_qr_image_endpoint(self):
        with patch.object(app, "icloud_is_configured", return_value=True), patch.object(
            app, "ensure_icloud_directory"
        ) as ensure_directory:
            directory = self.client.post(
                "/api/directories",
                json={"path": "Rechnungen/2026"},
                environ_base=self.environ,
            )
        self.assertEqual(directory.status_code, 201)
        self.assertEqual(directory.get_json()["directory"], "Rechnungen/2026")
        ensure_directory.assert_any_call("Rechnungen/2026")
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
        self.assertEqual(qr.status_code, 404)
        self.assertEqual(app.read_settings()["routes"][0]["code"], "INVOICE-2026")

    def test_rejects_duplicate_qr_code(self):
        payload = {"code": "SAME", "folder": "Eingang", "format": "pdf"}
        first = self.client.post("/api/routes", json=payload, environ_base=self.environ)
        second = self.client.post("/api/routes", json=payload, environ_base=self.environ)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)

    def test_manual_save_exports_multipage_pdf(self):
        pages = [self.make_page("red"), self.make_page("blue")]
        scan_id = app.pending_scan_record(pages)
        with patch.object(app, "icloud_is_configured", return_value=True):
            response = self.client.post(
                f"/api/scans/{scan_id}/save",
                json={"folder": "Eingang", "filename": "Stapel", "format": "pdf"},
                environ_base=self.environ,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["saved"], ["Eingang/Stapel.pdf"])
        self.assertTrue(self.cloud_files["Eingang/Stapel.pdf"].startswith(b"%PDF"))
        self.assertNotIn(scan_id, app.pending_scans)
        self.assertFalse((self.data / "pending_scans" / scan_id).exists())

    def test_manual_save_requires_icloud_and_preserves_scan(self):
        scan_id = app.pending_scan_record([self.make_page("red")])
        response = self.client.post(
            f"/api/scans/{scan_id}/save",
            json={"folder": "Eingang", "filename": "Scan", "format": "pdf"},
            environ_base=self.environ,
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn(scan_id, app.pending_scans)

    def test_directory_list_requires_icloud_connection(self):
        response = self.client.get("/api/directories", environ_base=self.environ)
        self.assertEqual(response.status_code, 409)

    def test_directory_list_reads_icloud_directories(self):
        with patch.object(app, "icloud_is_configured", return_value=True), patch.object(
            app, "list_icloud_directories", return_value=["Rechnungen", "Rechnungen/2026"]
        ), patch.object(app, "ensure_icloud_directory") as ensure_directory:
            response = self.client.get("/api/directories", environ_base=self.environ)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["directories"],
            ["Rechnungen", "Rechnungen/2026"],
        )
        ensure_directory.assert_called_once_with("")

    def test_failed_icloud_upload_keeps_scan_and_cleans_temporary_export(self):
        scan_id = app.pending_scan_record([self.make_page("red"), self.make_page("blue")])

        upload_attempts = []

        def fail_once_then_upload(filepath, folder):
            filepath = Path(filepath)
            upload_attempts.append(filepath)
            if len(upload_attempts) == 2:
                raise RuntimeError("temporary upload failure")
            self.cloud_files[f"{folder}/{filepath.name}"] = filepath.read_bytes()
            return f"icloud:Scan Server/{folder}/{filepath.name}"

        with patch.object(app, "icloud_is_configured", return_value=True), patch.object(
            app, "upload_to_icloud",
            side_effect=fail_once_then_upload,
        ), patch.object(app, "export_scan", wraps=app.export_scan) as export:
            request_data = {
                "folder": "Eingang",
                "filename": "Retry",
                "format": "pdf-single",
            }
            failed = self.client.post(
                f"/api/scans/{scan_id}/save",
                json=request_data,
                environ_base=self.environ,
            )
            self.assertEqual(failed.status_code, 502)
            self.assertIn(scan_id, app.pending_scans)
            retried = self.client.post(
                f"/api/scans/{scan_id}/save",
                json=request_data,
                environ_base=self.environ,
            )
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(export.call_count, 2)
        self.assertEqual(len(upload_attempts), 4)
        self.assertTrue(all(not path.exists() for path in upload_attempts))
        self.assertEqual(
            set(self.cloud_files),
            {"Eingang/Retry-001.pdf", "Eingang/Retry-002.pdf"},
        )
        self.assertNotIn(scan_id, app.pending_scans)

    def test_export_chooses_nonconflicting_name_from_icloud(self):
        scan_id = app.pending_scan_record([self.make_page("red")])
        self.cloud_files["Eingang/Scan.pdf"] = b"existing cloud document"
        with patch.object(app, "icloud_is_configured", return_value=True):
            response = self.client.post(
                f"/api/scans/{scan_id}/save",
                json={"folder": "Eingang", "filename": "Scan", "format": "pdf"},
                environ_base=self.environ,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["saved"], ["Eingang/Scan-2.pdf"])
        self.assertTrue(self.cloud_files["Eingang/Scan-2.pdf"].startswith(b"%PDF"))

    def test_single_page_pdf_export_creates_one_pdf_per_page(self):
        scan_id = app.pending_scan_record([self.make_page("red"), self.make_page("blue")])
        with patch.object(app, "icloud_is_configured", return_value=True):
            response = self.client.post(
                f"/api/scans/{scan_id}/save",
                json={"folder": "Eingang", "filename": "Seite", "format": "pdf-single"},
                environ_base=self.environ,
            )
        self.assertEqual(response.status_code, 200)
        saved = response.get_json()["saved"]
        self.assertEqual(saved, ["Eingang/Seite-001.pdf", "Eingang/Seite-002.pdf"])
        self.assertTrue(all(self.cloud_files[item].startswith(b"%PDF") for item in saved))

    def test_pending_scan_can_be_listed_and_cleared(self):
        scan_id = app.pending_scan_record([self.make_page("red")])
        listing = self.client.get("/api/scans", environ_base=self.environ)
        self.assertEqual(listing.status_code, 200)
        session = listing.get_json()["sessions"][0]
        self.assertEqual(session["scan_id"], scan_id)
        self.assertEqual(session["pages"], 1)
        cleared = self.client.delete(f"/api/scans/{scan_id}", environ_base=self.environ)
        self.assertEqual(cleared.status_code, 200)
        self.assertNotIn(scan_id, app.pending_scans)
        self.assertFalse((self.data / "pending_scans" / scan_id).exists())

    def test_manual_duplex_interleaves_reversed_back_pages_and_persists_state(self):
        scanner = {
            "id": "duplex-scanner",
            "name": "Duplex",
            "host": "192.168.1.10",
            "port": 80,
            "scheme": "http",
            "root": "eSCL",
            "base_url": "http://192.168.1.10",
        }
        app.discovered_scanners[scanner["id"]] = scanner
        fronts = [self.make_page("red"), self.make_page("blue")]
        backs = [self.make_page("green"), self.make_page("yellow")]
        with patch.object(app, "perform_scan", side_effect=[fronts, backs]):
            first = self.client.post(
                "/api/scan",
                json={
                    "scanner_id": scanner["id"],
                    "mode": "manual",
                    "source": "Feeder",
                    "duplex_mode": "manual",
                    "duplex_phase": "front",
                },
                environ_base=self.environ,
            )
            scan_id = first.get_json()["scan_id"]
            self.assertTrue((self.data / "pending_scans" / scan_id / "duplex.json").is_file())
            blocked_save = self.client.post(
                f"/api/scans/{scan_id}/save",
                json={"folder": "Eingang", "filename": "Scan", "format": "pdf"},
                environ_base=self.environ,
            )
            self.assertEqual(blocked_save.status_code, 409)
            second = self.client.post(
                "/api/scan",
                json={
                    "scanner_id": scanner["id"],
                    "mode": "manual",
                    "source": "Feeder",
                    "duplex_mode": "manual",
                    "duplex_phase": "back",
                    "session_id": scan_id,
                },
                environ_base=self.environ,
            )
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.get_json()["duplex_complete"])
        expected = [fronts[0], backs[1], fronts[1], backs[0]]
        self.assertEqual(app.pending_scans[scan_id], expected)
        self.assertFalse((self.data / "pending_scans" / scan_id / "duplex.json").exists())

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

    def test_auto_scan_with_invalid_qr_payload_returns_recoverable_preview(self):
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
        with patch.object(app, "icloud_is_configured", return_value=True), patch.object(
            app, "perform_scan", return_value=[self.make_page("red")]
        ), patch.object(app, "decode_qr", return_value='{"unknown":"payload"}'):
            response = self.client.post(
                "/api/scan",
                json={"scanner_id": scanner["id"], "mode": "auto"},
                environ_base=self.environ,
            )
        self.assertEqual(response.status_code, 422)
        result = response.get_json()
        self.assertEqual(result["qr_code"], '{"unknown":"payload"}')
        self.assertEqual(len(result["page_urls"]), 1)
        self.assertIn(result["scan_id"], app.pending_scans)

    def test_auto_scan_requires_icloud_before_scanning(self):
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
        with patch.object(app, "icloud_is_configured", return_value=False), patch.object(
            app, "perform_scan"
        ) as perform_scan:
            response = self.client.post(
                "/api/scan",
                json={"scanner_id": scanner["id"], "mode": "auto"},
                environ_base=self.environ,
            )
        self.assertEqual(response.status_code, 409)
        perform_scan.assert_not_called()

    def test_auto_scan_saves_using_self_describing_qr_payload(self):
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
        qr_payload = json.dumps({
            "app": "scanserver",
            "version": 1,
            "folder": "Invoices",
            "filename": "Invoice",
            "format": "pdf",
        })
        with patch.object(app, "icloud_is_configured", return_value=True), patch.object(
            app, "perform_scan", return_value=[self.make_page("red")]
        ), patch.object(app, "decode_qr", return_value=qr_payload):
            response = self.client.post(
                "/api/scan",
                json={"scanner_id": scanner["id"], "mode": "auto"},
                environ_base=self.environ,
            )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(self.cloud_files["Invoices/Invoice.pdf"].startswith(b"%PDF"))
        self.assertEqual(response.get_json()["qr_code"], qr_payload)

    def test_qr_payload_rejects_unknown_version_and_unsafe_folder(self):
        self.assertIsNone(app.parse_scan_qr('{"app":"scanserver","version":2}'))
        self.assertIsNone(app.parse_scan_qr('{"app":"scanserver","version":true}'))
        with self.assertRaises(ValueError):
            app.parse_scan_qr(
                '{"app":"scanserver","version":1,"folder":"../outside","format":"pdf"}'
            )
        with self.assertRaises(ValueError):
            app.parse_scan_qr(
                '{"app":"scanserver","version":1,"folder":["Invoices"],"format":"pdf"}'
            )

    def test_pending_duplex_state_is_restored_from_disk(self):
        scan_id = app.pending_scan_record([self.make_page("red")])
        state = {"front_start": 0, "front_count": 1, "mode": "auto"}
        app.manual_duplex_sessions[scan_id] = state
        app.persist_manual_duplex_state(scan_id, state)
        export_state = {
            "signature": ("Invoices", "Invoice", "pdf"),
            "names": ["Invoice.pdf"],
        }
        app.pending_exports[scan_id] = export_state
        app.persist_pending_export(scan_id, {
            "signature": list(export_state["signature"]),
            "names": export_state["names"],
        })
        app.pending_scans.clear()
        app.manual_duplex_sessions.clear()
        app.pending_exports.clear()
        app.restore_pending_scans()
        self.assertEqual(app.pending_scans[scan_id], [self.make_page("red")])
        self.assertEqual(app.manual_duplex_sessions[scan_id], state)
        session = self.client.get("/api/scans", environ_base=self.environ).get_json()["sessions"][0]
        self.assertTrue(session["duplex_pending"])
        self.assertEqual(session["mode"], "auto")
        self.assertEqual(app.pending_exports[scan_id], export_state)

    def test_i_cloud_setup_does_not_accept_empty_credentials(self):
        response = self.client.post(
            "/api/icloud/setup",
            json={"apple_id": "", "password": ""},
            environ_base=self.environ,
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
