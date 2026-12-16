# PVE Update-Center

Deutsches Dashboard für laufende Linux-Container auf einem einzelnen Proxmox-VE-Knoten. Python 3.10+ und SQLite ab 3.38, keine pip-Pakete.

## Installation

Auf dem Proxmox-Host als root mit Git-Zugriff auf dieses private Repository ausführen. Die Passwortdatei nur bei der Erstinstallation anlegen.

```bash
git clone --branch main https://github.com/Buggenbrood/pve-update-center.git /opt/pve-update-center
cd /opt/pve-update-center
test -x /usr/sbin/pct
umask 077
echo "CENTER_PASSWORD=$(openssl rand -hex 24)" > /etc/pve-update-center.env
cat /etc/pve-update-center.env
install -m 644 pve-update-center.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now pve-update-center
systemctl status pve-update-center
```

Auf dem eigenen Rechner einen SSH-Tunnel öffnen und den Hostnamen anpassen.

```bash
ssh -N -L 127.0.0.1:8787:127.0.0.1:8787 root@PVE-HOST
```

[Dashboard öffnen](http://127.0.0.1:8787/) und mit **admin** und dem Wert hinter CENTER_PASSWORD= anmelden. Passwort sicher verwahren. Der Server lauscht nur lokal. HTTP Basic ausschließlich lokal oder im SSH-Tunnel verwenden. Keine öffentliche Portfreigabe einrichten.

## Erster Lauf

1. Über **Dienst hinzufügen** einen Namen und die lokale CT-ID eintragen. Mit dem Befehl `id && hostname` und Intervall 0 beginnen.
2. **Jetzt starten** wählen. Das Dashboard aktualisiert sich alle 15 Sekunden. Unter **Protokolle** einen Lauf öffnen und die Container-Identität prüfen.
3. Über **Bearbeiten** einen zum Dienst passenden, nicht interaktiven Befehl hinterlegen. Für Debian-Systempakete beispielsweise `apt-get update && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y`. Vor automatischen Updates Backups und Wiederherstellung prüfen.
4. Ein Intervall von 24 startet den ersten automatischen Lauf nach 24 Stunden. Speichern setzt den Zeitplan neu. 0 pausiert die Automatik. Bereits eingereihte Läufe behalten ihren Befehl. Überfällige Termine werden einmal nachgeholt. Manuelle Läufe verschieben künftige Termine nicht.

Der Dienst läuft als root auf dem Host und ruft für jeden Auftrag `pct exec CTID -- /bin/sh -c BEFEHL` auf. Nur vertrauenswürdigen Administratoren Zugriff gewähren. Befehle laufen mit Root-Rechten im Container. Bei Wiederverwendung einer CT-ID vorher die Automatik deaktivieren. Gestoppte Container werden nicht gestartet. Alle Aufträge laufen nacheinander. Nach einer Stunde wird der lokale pct-Prozess beendet. Nach Abbruch oder Zeitlimit vor einem erneuten Start im Container prüfen, ob der Prozess weiterläuft.

**Letzter Erfolg** ist der Abschluss des letzten Befehls mit Exit-Code 0, auch wenn keine neue Paketversion verfügbar war. Zeiten entsprechen der Host-Zeitzone. Befehl und gemeinsame Standard- und Fehlerausgabe werden nach Abschluss im Klartext in /var/lib/pve-update-center/center.sqlite aufbewahrt. Keine Geheimnisse in Befehlen oder Ausgaben verwenden. Ausgabe wird im Arbeitsspeicher gesammelt. Nur Befehle mit begrenzter Ausgabe verwenden und Speicherplatz überwachen, da keine automatische Löschung erfolgt.

## Diagnose und Tests

`journalctl -u pve-update-center` zeigt Serverfehler. Mit `python3 -m unittest -v` im Projektordner laufen die Tests ohne Proxmox und ohne echte Container-Updates.
