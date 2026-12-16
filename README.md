# PVE Update-Center

Das Dashboard läuft in einem eigenen unprivilegierten Debian-LXC (Debian 12 oder neuer, systemd). Es erreicht die Zielcontainer direkt über SSH, auch über Knotengrenzen hinweg. Kein Dienst auf dem Proxmox-Host, kein Proxmox-API-Token und kein Nesting erforderlich.

## Installation im Management-LXC

Als root im neuen Container ausführen. Für das private Repository benötigt Git Lesezugriff. Den Schlüssel für die Zielcontainer getrennt vom Git-Zugang halten.

```bash
apt-get update
apt-get install -y python3 git openssh-client openssl
git clone --branch main https://github.com/Buggenbrood/pve-update-center.git /opt/pve-update-center
cd /opt/pve-update-center
useradd --system --user-group --home-dir /var/lib/pve-update-center --shell /usr/sbin/nologin pve-update
install -d -m 0750 -g pve-update /etc/pve-update-center
ssh-keygen -t ed25519 -N '' -f /etc/pve-update-center/id_ed25519
chown pve-update:pve-update /etc/pve-update-center/id_ed25519
touch /etc/pve-update-center/known_hosts
chmod 644 /etc/pve-update-center/known_hosts
cat /etc/pve-update-center/id_ed25519.pub
umask 077
echo "CENTER_PASSWORD=$(openssl rand -hex 24)" > /etc/pve-update-center.env
cat /etc/pve-update-center.env
install -m 644 pve-update-center.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now pve-update-center
systemctl status pve-update-center
```

Auf dem eigenen Rechner einen SSH-Tunnel öffnen und Benutzer und Hostnamen anpassen. Dafür muss ein SSH-Zugang zum Management-LXC bestehen.

```bash
ssh -N -L 127.0.0.1:8787:127.0.0.1:8787 adminuser@MANAGEMENT-LXC
```

[Dashboard öffnen](http://127.0.0.1:8787/) und mit **admin** und dem Wert hinter CENTER_PASSWORD= anmelden. Passwort sicher verwahren. Der Server lauscht nur lokal. HTTP Basic ausschließlich lokal oder im SSH-Tunnel verwenden. Keine öffentliche Portfreigabe einrichten.

## Zielcontainer verbinden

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

## Erster Lauf

1. Über **Dienst hinzufügen** einen Namen und die CT-ID als Kennzeichnung sowie SSH-Ziel (z. B. `updates@192.168.1.101`) und Port eintragen. Mit dem Befehl `id && hostname` und Intervall 0 beginnen.
2. **Jetzt starten** wählen. Das Dashboard aktualisiert sich alle 15 Sekunden. Unter **Protokolle** einen Lauf öffnen und die Container-Identität prüfen.
3. Über **Bearbeiten** einen zum Dienst passenden, nicht interaktiven Befehl hinterlegen. Mit den entsprechenden Rechten auf dem Ziel für Debian-Systempakete beispielsweise `apt-get update && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y`. Vor automatischen Updates Backups und Wiederherstellung prüfen.
4. Ein Intervall von 24 startet den ersten automatischen Lauf nach 24 Stunden. Speichern setzt den Zeitplan neu. 0 pausiert die Automatik. Bereits eingereihte Läufe behalten ihren Befehl. Überfällige Termine werden einmal nachgeholt. Manuelle Läufe verschieben künftige Termine nicht.

Der Dienst läuft als pve-update im Management-LXC. Ausschließlich das SSH-Ziel bestimmt den Ausführungsort. Die CT-ID wird nicht gegen Proxmox geprüft. Nur vertrauenswürdigen Administratoren Zugriff gewähren. Eingereihte Läufe behalten Ziel, Port und Befehl. Gestoppte Container werden nicht gestartet. Alle Aufträge laufen nacheinander. Nach einer Stunde wird der lokale SSH-Prozess beendet. Nach Abbruch oder Zeitlimit vor einem erneuten Start im Container prüfen, ob der Prozess weiterläuft.

**Letzter Erfolg** ist der Abschluss des letzten Befehls mit Exit-Code 0, auch wenn keine neue Paketversion verfügbar war. Zeiten entsprechen der Zeitzone des Management-LXC. Befehl und gemeinsame Standard- und Fehlerausgabe werden nach Abschluss im Klartext in /var/lib/pve-update-center/center.sqlite aufbewahrt. Keine Geheimnisse in Befehlen oder Ausgaben verwenden. Ausgabe wird im Arbeitsspeicher gesammelt. Nur Befehle mit begrenzter Ausgabe verwenden und Speicherplatz überwachen, da keine automatische Löschung erfolgt.

## Diagnose und Tests

`journalctl -u pve-update-center` zeigt Serverfehler. Mit `python3 -m unittest -v` im Projektordner laufen die Tests ohne Proxmox und ohne echte Container-Updates.


## Wechsel von der Host-Version

Den alten Dienst vor dem Wechsel mit `systemctl disable --now pve-update-center` auf dem Host stoppen. Bei Bedarf die gestoppte Datenbank samt vorhandenen SQLite-Begleitdateien vor dem ersten Start in /var/lib/pve-update-center/ im Management-LXC übernehmen und dem Benutzer pve-update übereignen. Vorher sichern. Bei der Migration werden Zeitpläne pausiert und offene Aufträge abgebrochen. Die Historie bleibt erhalten. Für jeden Dienst SSH-Ziel eintragen, manuell testen und das Intervall erneut setzen.
