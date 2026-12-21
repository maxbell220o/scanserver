# Scan Server für Home Assistant

Der Scan Server ist eine Home-Assistant-App für Mopria/eSCL-Netzwerkscanner.
Er unterstützt mehrseitige Stapel, Simplex- und Duplexscans, Seitenbearbeitung
und die Ablage in iCloud Drive. Ein MCP-Server ist noch nicht enthalten.

## Installation

1. Dieses Repository in Home Assistant unter **Einstellungen > Apps >
   App-Store > ⋮ > Repositories** hinzufügen.
2. **Scan Server** installieren und starten. Die Oberfläche wird über Home
   Assistant Ingress geöffnet.
3. Unter **iCloud Drive** die Verbindung herstellen. iCloud ist erforderlich,
   bevor Scans gespeichert oder automatisch abgelegt werden können.

## Scanner und Scans

- Die Suche findet Mopria/eSCL-Scanner über mDNS (`_uscan._tcp` und
  `_uscans._tcp`). Für Scanner in anderen VLANs kann eine private Scanner-IP
  manuell verbunden werden.
- Manuelle Scans können als ein mehrseitiges PDF, als einzelne PDFs oder als
  JPG-/PNG-Dateien gespeichert werden. Seiten lassen sich drehen, sortieren,
  löschen und mit überprüfbaren Vorschlägen zuschneiden.
- Der Stapel unterstützt bis zu 500 Seiten. Noch nicht gespeicherte Stapel
  bleiben bei einem App-Neustart erhalten.
- Duplex wird automatisch unterstützt, wenn der Scanner beidseitigen ADF-Scan
  meldet. Alternativ kann der Papierstapel zwischen Vorder- und Rückseitenscan
  manuell gewendet werden.
- Fertige Scans werden ausschließlich in iCloud Drive abgelegt; es gibt keine
  dauerhafte lokale Kopie. Noch nicht gespeicherte Entwürfe werden bis zum
  Upload oder Löschen vorübergehend unter `/data/pending_scans` behalten.
  Exportdateien liegen nur während des Uploads in einem temporären Verzeichnis
  und werden danach automatisch entfernt.
- Bereits vorhandene lokale Kopien aus älteren Versionen unter
  `/media/scanserver` werden beim Upgrade nicht automatisch gelöscht.
- Die Seite **Ordner** zeigt und erstellt Verzeichnisse direkt im iCloud-Ordner
  `Scan Server`.

## Selbstbeschreibende QR-Codes

Die QR-Ablage-Seite zeigt das JSON-Format. Eine AI oder ein externes Werkzeug
kann dieses JSON direkt als QR-Code codieren; der Scan Server muss den QR-Code
nicht erstellen und erfordert keine vorher angelegte Regel.

```json
{
  "app": "scanserver",
  "version": 1,
  "folder": "Rechnungen/2026",
  "filename": "Rechnung",
  "format": "pdf"
}
```

`folder` ist relativ zum iCloud-Ordner `Scan Server`. Unterstützte Formate sind
`pdf` (mehrseitig), `pdf-single` (ein PDF je Seite), `jpg` und `png`. Der Server
validiert Payload-Version, Zielpfad und Format vor dem Export. Frühere
QR-Regeln werden als Legacy-Fallback unterstützt, neue Regeln sind aber nicht
erforderlich.

## iCloud Drive

iCloud Drive wird über Rclone verbunden; Apple kann eine Zwei-Faktor-Bestätigung
verlangen. Zugangsdaten gehören nicht in GitHub oder Logs. Rclones gespeichertes
Passwort ist nur obfuskiert, nicht verschlüsselt.

## Entwicklung und Grenzen

Die App verwendet Flask, eSCL, ZXing-C++, Pillow, ReportLab und Rclone. Tests
starten mit `python -m unittest discover -s tests -v`. Es werden die
Add-on-Architekturen amd64 und aarch64 angeboten.
