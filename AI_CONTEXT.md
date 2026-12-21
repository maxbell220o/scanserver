# Informationen für KI-Assistenten

## Projektzweck

Dies ist eine Home-Assistant-App (Supervisor Ingress), die Mopria/eSCL-
Netzwerkscanner findet und Scan-Dateien verwaltet. Sie ist eine eigenständige
Python/Flask-App; die Windows-Anwendung StapelScan unter `scanner app` ist die
Referenz für das eSCL-Protokoll, nicht eine Build-Abhängigkeit.

## Hauptabläufe

- UI-Seiten: `/` (Scanner und Scannen), `/directories`, `/routes`, `/icloud`.
- `POST /api/scanners/discover`: mDNS-Suche nach `_uscan._tcp` und
  `_uscans._tcp`; gefundene Scanner werden nur im Arbeitsspeicher gehalten.
- `POST /api/scan`: eSCL-Auftrag und Seitenabruf. Im manuellen Modus kommen
  Scan-ID und Vorschau-URLs zurück. Im Automatikmodus wird QR erkannt, eine
  passende Regel gesucht und die Datei direkt abgelegt.
- `POST /api/scans/<id>/save`: manuelle Ablage als mehrseitiges PDF oder einzelne
  JPG-/PNG-Seiten. Daten können zusätzlich mit Rclone in iCloud kopiert werden.
- `/api/directories` und `/api/routes`: Ordner und QR-Zuordnungen verwalten.
- `/api/icloud/*`: iCloud-Konfiguration mit möglicher Apple-2FA.

## Daten und Sicherheit

- `DATA_DIR` (Home Assistant: `/data`): QR-Regeln, Rclone-Konfiguration und
  Scan-Konfiguration.
- `SCAN_DIR` (Home Assistant: `/media/scanserver`): fertige Scans.
- API-Anfragen akzeptiert die App nur vom Supervisor-Ingress (`172.30.32.2`;
  via `SUPERVISOR_IP` überschreibbar).
- Ordnerpfade müssen relativ bleiben; Pfadsegmente `..` sind ungültig.
- iCloud-Zugangsdaten weder protokollieren noch in Repository-Dateien speichern.
- Manuell gescannte, noch nicht gespeicherte Seiten liegen nur im Arbeitsspeicher
  und gehen bei einem Neustart verloren.
- Keine beliebigen Netzwerk-URLs aus API-Eingaben abrufen. Scanner-Endpunkte
  kommen aus mDNS-Ergebnissen.

## Entwicklung und Grenzen

Die App startet lokal mit Python über `python scanserver/app.py`; für lokale
API-Tests muss `SUPERVISOR_IP` auf `127.0.0.1` gesetzt sein. Tests sollten
Netzwerk, mDNS, Rclone und Apple-Login mocken. Der MCP-Server ist für einen
späteren Arbeitsschritt vorgesehen und gehört aktuell nicht zum Funktionsumfang.
