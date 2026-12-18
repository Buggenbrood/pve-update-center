# PVE Update-Center

Das Dashboard läuft in einem eigenen unprivilegierten Debian-LXC (Debian 12 oder neuer, systemd). Es erreicht die Zielcontainer direkt über SSH, auch über Knotengrenzen hinweg. Kein Dienst auf dem Proxmox-Host, kein Proxmox-API-Token und kein Nesting erforderlich.

## Neuer LXC direkt aus der Proxmox-Shell

Auf dem gewünschten PVE-Knoten als root unter **Shell** einfügen. Dieser Aufruf legt einen **neuen** Container an. Für Updates eines bestehenden Containers den nächsten Abschnitt verwenden.

```bash
(set -e; command -v git >/dev/null || { apt-get update && apt-get install -y git ca-certificates; }; d=$(mktemp -d); trap 'rm -rf "$d"' EXIT; git clone --depth 1 -b main https://github.com/Buggenbrood/pve-update-center.git "$d"; bash "$d/create-lxc.sh")
```

Der Aufruf installiert Git und CA-Zertifikate auf dem Host, falls Git fehlt. Das öffentliche Repository lässt sich ohne Anmeldung herunterladen. Der temporäre Checkout von main wird beim Beenden entfernt. Der Installer überträgt nur die Programm- und Installationsdateien, keine Git-Konfiguration.

- Freie CT-ID, Hostname, aktive Speicher für Container und Templates sowie Linux-Bridge auswählen.
- DHCP mit fester Zuordnung oder freie statische IPv4-Adresse mit Präfix und Gateway wählen. Host und Container benötigen Internetzugang und funktionierendes DNS.
- Übersicht prüfen und mit **j** bestätigen. Der Assistent lädt bei Bedarf das Debian-12-Standardtemplate für amd64, erstellt den unprivilegierten LXC mit Autostart, 1 CPU-Kern, 1 GiB RAM, 512 MiB Swap und 8 GiB Speicher und startet die Installation darin.
- Am Ende URL, Benutzer, Passwort und Zertifikatsfingerabdruck sichern. HTTPS-Port 8787 auf das Verwaltungsnetz beschränken. Für die Anbindung der Dienste siehe [Zielcontainer verbinden](#zielcontainer-verbinden).

Zur Administration auf dem Host `pct enter CTID` verwenden. Der Assistent fragt das Root-Passwort für den neuen LXC zweimal verdeckt ab (mindestens 12 Zeichen). Es gilt für die Linux-Konsole des Containers. Das Dashboard erhält ein separates Passwort für admin. SSH-Root-Login wird nicht eingerichtet. Bei einem Fehler bleibt ein bereits erstellter Container erhalten. Nach Behebung der Ursache im Container `bash /root/pve-update-setup/install.sh` ausführen, sofern alle Dateien übertragen wurden. Andernfalls den folgenden Aufruf im Container nutzen. Den Host-Assistenten nur für neue Container verwenden.

## Installation und Updates im bestehenden Management-LXC

In der Proxmox-Konsole **im eigenen Management-LXC** als root diesen Aufruf einfügen. Empfohlen wird ein frischer Debian-12- oder Debian-13-Container mit fester IPv4-Adresse, systemd und Internetzugang. Port 8787 muss frei oder bereits vom Update-Center belegt sein.

```bash
(set -e; apt-get update; apt-get install -y git ca-certificates; d=$(mktemp -d); trap 'rm -rf "$d"' EXIT; git clone --depth 1 -b main https://github.com/Buggenbrood/pve-update-center.git "$d"; bash "$d/install.sh")
```

Git lädt den aktuellen Stand von main ohne Anmeldung. Der temporäre Checkout wird anschließend gelöscht.

1. Der Assistent installiert fehlende Pakete und testet die Anwendung.
2. Die gewünschte lokale IPv4-Adresse auswählen oder die Vorgabe mit Enter übernehmen und bestätigen.
3. Der Installer legt Dienstkonto, Anmeldedaten, SSH-Schlüssel und HTTPS-Zertifikat an und startet den systemd-Dienst.
4. Die angezeigte HTTPS-Adresse direkt im Browser öffnen. Das Zertifikat ist selbstsigniert. Vor dem Bestätigen der Browserwarnung den SHA-256-Fingerabdruck mit der Konsolenausgabe vergleichen. Mit **admin** und dem angezeigten Passwort anmelden. Kein SSH-Tunnel erforderlich.

Den Zugriff auf TCP 8787 per Firewall auf das eigene Verwaltungsnetz beschränken. Keine öffentliche Portfreigabe einrichten. Das Passwort steht für root in /etc/pve-update-center.env. Der öffentliche SSH-Schlüssel wird am Ende angezeigt. Die Einrichtung der Zielcontainer folgt unten.

**Manuelle Updates** erfolgen über denselben Aufruf. Vorher laufende Aufträge abschließen lassen, da der Dienst neu startet. Die Datenbank, Zugangsdaten und SSH-Schlüssel bleiben erhalten. Bei einer geänderten IP-Adresse oder weniger als 30 Tagen Restlaufzeit ersetzt der Installer das Zertifikat. Den Aufruf vor Ablauf des ein Jahr gültigen Zertifikats erneut ausführen. Beim Wechsel von einer bisherigen Installation mit SSH-Tunnel erfolgt der Zugriff anschließend direkt per HTTPS.

## Selbstaktualisierung unter „System“

Bei bestehenden Installationen den Installer im Management-LXC einmal wie oben ausführen. Wer sich noch nicht an dessen Konsole anmelden kann, verwendet in der PVE-Shell `pct enter CTID` mit der eigenen Container-ID und setzt **im Container** mit `passwd root` ein Passwort. Der Installer für bestehende Container verändert das Root-Passwort nicht.

Die Selbstaktualisierung ruft das öffentliche Repository ohne GitHub-Token ab. Bei einer älteren Installation mit hinterlegtem Token den Installer im LXC einmal erneut ausführen, um auch den separaten Update-Dienst zu ersetzen. Die Datei /etc/pve-update-center/github.token wird danach ignoriert. Ein ausschließlich dafür erstelltes Token kann anschließend auf GitHub widerrufen werden.

1. Im Dashboard **System → Nach Updates suchen** wählen. Der Dienst vergleicht den installierten Commit mit main.
2. Den angebotenen Commit ansehen und **Update installieren** wählen. Wurde main zwischenzeitlich geändert, erneut prüfen.
3. Der separate Systemdienst lädt die Programmdateien dieses Commits, führt die Anwendungstests ohne Root-Rechte aus und wechselt die Version, sofern kein Containerauftrag läuft. Nach dem Neustart erneut anmelden und unter **System** das Ergebnis prüfen. Wenn die HTTPS-Prüfung fehlschlägt, wird auf die vorigen Programmdateien zurückgeschaltet. Das ist keine Datenbanksicherung.

Über die Oberfläche werden center.py, style.css, test_center.py und README.md aktualisiert. Für neue Systemabhängigkeiten, den privilegierten Update-Dienst, systemd-Units und Zertifikate weiterhin den Installer im LXC verwenden. Vorherige Programmversionen bleiben unter /opt/pve-update-center/release-* erhalten. Diagnose mit `journalctl -u pve-center-updater.service`. Die Versionsanzeige bezieht sich auf den Stand der Anwendung.

## Anmeldung

Die Startseite zeigt das Anmeldeformular. Benutzername ist **admin**, das bisherige Passwort bleibt bei Updates erhalten. Das Dashboard benötigt Cookies. Eine Sitzung endet nach acht Stunden, beim Abmelden oder bei einem Neustart des Dienstes. Über **Abmelden** wird die aktuelle Sitzung auch auf dem Server beendet.

## Zielcontainer verbinden

Im angemeldeten Update-Center öffnet **Anleitung** die Schritt-für-Schritt-Hilfe unter `/anleitung`. Über **Dienst hinzufügen** oder **Bearbeiten** lässt sie sich in einem neuen Tab öffnen. Orange kennzeichnet den Ziel-LXC, Blau den Management-LXC. In Schritt 5 passen Ziel-IP und SSH-Port den Befehl für known_hosts und das SSH-Ziel an. Ein Klick auf einen Codeblock kopiert dessen Inhalt. Die Anleitung enthält ein Debian-Beispiel, die Einrichtung beider SSH-Schlüssel, einen Verbindungstest und Hilfe zu typischen Fehlermeldungen.

Im Ziel-LXC muss ein SSH-Server erreichbar sein. Den öffentlichen Schlüssel aus der Ausgabe von id_ed25519.pub im Ziel als eigene Zeile in ~/.ssh/authorized_keys des vorgesehenen Benutzers hinterlegen. Nur die benötigten Rechte vergeben. Für Paketupdates eignet sich ein dedizierter Benutzer mit sudo-Recht für ein festes, root-eigenes Update-Skript. Das Dashboard kann beliebige Befehle mit den Rechten dieses SSH-Kontos ausführen.

Über die vertrauenswürdige Konsole des Ziel-LXC dessen öffentlichen Hostschlüssel auslesen.

```bash
cat /etc/ssh/ssh_host_ed25519_key.pub
```

Im Management-LXC diesen Schlüssel mit der exakten Zieladresse in /etc/pve-update-center/known_hosts eintragen. Das folgende Beispiel zeigt das Format. Den Platzhalter durch die vollständigen Schlüsseldaten ersetzen. Für andere Ports lautet das erste Feld beispielsweise [192.168.1.101]:2222.

```text
192.168.1.101 ssh-ed25519 AAAA...
```

Unbekannte oder veränderte Hostschlüssel werden abgelehnt. Nur den öffentlichen Client-Schlüssel an die Ziele verteilen. Der private Schlüssel verbleibt im Management-LXC.

## Community Scripts

Für einen Ziel-LXC mit installiertem `/usr/bin/update` zuerst die SSH-Verbindung mit `id && hostname` testen. Unter **Anleitung → Schritt 7 → Community Scripts** den Einrichtungsblock einmal als root im Ziel-LXC ausführen. Er erlaubt dem Konto `updates` den Aufruf des festen Helfers ohne Argumente. Bei einem anderen SSH-Konto die Kontoeinträge im Block entsprechend anpassen. Eine vorhandene APT-Freigabe bleibt bestehen.

Unter **Bearbeiten → Update-Methode** die Option **Community Scripts** wählen und speichern. Das gilt auch für bestehende Dienste mit diesem Befehl. Über SSH als root wird der installierte Updater direkt gestartet, sonst über `sudo -n /usr/local/sbin/pve-center-community`. Andere Befehle bleiben unverändert.

Wie im [Community-Scripts-Updater](https://github.com/community-scripts/ProxmoxVE/blob/main/tools/pve/update-apps.sh) wird `PHS_SILENT=1` gesetzt. Die Anwendung kann als root externen Code nachladen. Vorher sichern und mit Intervall 0 manuell testen. Protokoll und Anwendungsversion prüfen. Ein erfolgreicher Exit-Code garantiert keinen Versionswechsel. Skripte mit zwingenden Rückfragen sind für unbeaufsichtigte Läufe ungeeignet.

## Update-Methode auswählen

Beim Hinzufügen und Bearbeiten stehen **APT**, **Community Scripts** und **Eigener Update-Befehl** zur Auswahl. Die ersten beiden Optionen setzen den passenden Befehl automatisch ein. Die benötigten Freigaben im Ziel-LXC beschreibt Schritt 7 der Anleitung. Bei neuen Diensten ist für den Verbindungstest **Eigener Update-Befehl** vorausgewählt. Bestehende Dienste werden anhand des gespeicherten Befehls zugeordnet.

## Erster Lauf

1. Über **Dienst hinzufügen** einen Namen und die CT-ID als Kennzeichnung sowie SSH-Ziel (z. B. `updates@192.168.1.101`) und Port eintragen. Mit dem Befehl `id && hostname` und Intervall 0 beginnen.
2. **Jetzt starten** wählen. Das Dashboard aktualisiert sich alle 15 Sekunden. Unter **Protokolle** einen Lauf öffnen und die Container-Identität prüfen.
3. Über **Bearbeiten** einen zum Dienst passenden, nicht interaktiven Befehl hinterlegen. Für Debian-Systempakete zuerst als root im Ziel-LXC die Freigabe unter **Anleitung → Schritt 7** einrichten und danach im Dashboard **APT** wählen. Vor automatischen Updates Backups und Wiederherstellung prüfen.
4. Ein Intervall von 24 startet den ersten automatischen Lauf nach 24 Stunden. Speichern setzt den Zeitplan neu. 0 pausiert die Automatik. Bereits eingereihte Läufe behalten ihren Befehl. Überfällige Termine werden einmal nachgeholt. Manuelle Läufe verschieben künftige Termine nicht.

Der Dienst läuft als pve-update im Management-LXC. Ausschließlich das SSH-Ziel bestimmt den Ausführungsort. Die CT-ID wird nicht gegen Proxmox geprüft. Nur vertrauenswürdigen Administratoren Zugriff gewähren. Eingereihte Läufe behalten Ziel, Port und Befehl. Gestoppte Container werden nicht gestartet. Alle Aufträge laufen nacheinander. Nach einer Stunde wird der lokale SSH-Prozess beendet. Nach Abbruch oder Zeitlimit vor einem erneuten Start im Container prüfen, ob der Prozess weiterläuft.

**Letzter Erfolg** ist der Abschluss des letzten Befehls mit Exit-Code 0, auch wenn keine neue Paketversion verfügbar war. Zeiten entsprechen der Zeitzone des Management-LXC. Befehl und gemeinsame Standard- und Fehlerausgabe werden nach Abschluss im Klartext in /var/lib/pve-update-center/center.sqlite aufbewahrt. Keine Geheimnisse in Befehlen oder Ausgaben verwenden. Ausgabe wird im Arbeitsspeicher gesammelt. Nur Befehle mit begrenzter Ausgabe verwenden und Speicherplatz überwachen, da keine automatische Löschung erfolgt.

## Diagnose und Tests

`journalctl -u pve-update-center` zeigt Serverfehler. Mit `python3 -m unittest -v` im Projektordner laufen die Tests ohne Proxmox und ohne echte Container-Updates.


## Wechsel von der Host-Version

Den alten Dienst vor dem Wechsel mit `systemctl disable --now pve-update-center` auf dem Host stoppen. Bei Bedarf die gestoppte Datenbank samt vorhandenen SQLite-Begleitdateien vor dem ersten Start in /var/lib/pve-update-center/ im Management-LXC übernehmen und dem Benutzer pve-update übereignen. Vorher sichern. Bei der Migration werden Zeitpläne pausiert und offene Aufträge abgebrochen. Die Historie bleibt erhalten. Für jeden Dienst SSH-Ziel eintragen, manuell testen und das Intervall erneut setzen.
