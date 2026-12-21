# Scan Server für Home Assistant

Der Scan Server ist eine Home-Assistant-App für Mopria/eSCL-Netzwerkscanner.
Er unterstützt manuelle Scans mit eigener Ablage sowie automatische QR-Code-
Zuordnung zu einem Ordner und Dateiformat. Optional werden gespeicherte Dateien
in iCloud Drive kopiert. Ein MCP-Server ist noch nicht enthalten.

## Installation

1. Diesen Ordner in ein GitHub-Repository hochladen.
2. In Home Assistant **Einstellungen > Apps > App-Store > ⋮ > Repositories**
   öffnen und die Repository-URL hinzufügen.
3. **Scan Server** installieren und starten. Die Oberfläche wird über Home
   Assistant Ingress geöffnet.

## Nutzung

- Die Navigation öffnet getrennte Seiten für **Scannen**, **Ordner**,
  **QR-Ablage** und **iCloud Drive**.
- **Scanner suchen** findet Scanner im lokalen Netz über mDNS-Dienste
  `_uscan._tcp` und `_uscans._tcp`. Der Scanner muss Mopria/eSCL unterstützen.
  Die App nutzt Host-Netzwerkzugriff für mDNS. Falls Router oder VLANs
  Multicast blockieren, gib die private Scanner-IP im Bereich **Scanner** ein;
  die App prüft die üblichen eSCL-Ports automatisch.
- **Manuell speichern** scannt Seiten und zeigt eine Vorschau. Danach wählst du
  Ordner, Dateiname, PDF/JPG/PNG sowie optional iCloud Drive selbst.
- **Automatisch per QR-Code** sucht in den gescannten Seiten nach einem QR-Code.
  Lege vorher unter **Ordner & QR-Regeln** eine Regel für genau diesen Inhalt
  an. Die Regel bestimmt Ordner, Dateiname, Format und optional iCloud-Upload.
  Die QR-Code-Grafik kann in der Regelliste heruntergeladen oder gedruckt werden.
- **Ordner** werden unter `/media/scanserver` und in iCloud Drive unter
  `Scan Server/<Ordner>` angelegt.
- **iCloud Drive** verwendet Rclone. Beim Verbinden kann Apple eine
  Zwei-Faktor-Bestätigung verlangen. Die Anmeldung und Bestätigung laufen im
  Add-on; Zugangsdaten gehören nicht in GitHub oder Logs.
  Rclones gespeichertes Passwort ist nur obfuskiert und nicht verschlüsselt.

## Unterstützte Formate und Grenzen

Scans kommen als JPEG vom eSCL-Scanner. PDF-Ausgabe fasst alle Seiten in einer
Datei zusammen; JPG und PNG erzeugen eine Datei pro Seite. Ein Scan ist auf
100 Seiten und 100 MB begrenzt. Es werden nur die Add-on-Architekturen amd64
und aarch64 angeboten.

## Architektur

```text
repository.yaml
scanserver/
  app.py                 Flask-API, eSCL, QR-Erkennung, iCloud-Anbindung
  config.yaml            Home-Assistant-App-Metadaten
  Dockerfile             Python-App und Rclone
  requirements.txt
  templates/
    base.html            gemeinsame Navigation und Seitenlayout
    index.html           Scannen
    directories.html     Ordnerverwaltung
    routes.html          QR-Ablageregeln
    icloud.html          iCloud-Verbindung
  static/app.js
  static/styles.css
```

QR-Ablageregeln und Rclone-Konfiguration liegen persistent unter `/data`.
Scan-Dateien liegen persistent im Home-Assistant-Medienverzeichnis.
