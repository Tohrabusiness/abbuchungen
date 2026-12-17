# Server-Monitor

Kleine Web-App (PWA) für einen Linux-Server: Läuft er? Wie viel Strom zieht er jetzt und heute? Wie voll sind CPU, RAM, Grafikkarte und Festplatten?

- **Online / Offline**: Die App fragt alle 3 Sekunden nach. Antwortet der Server nicht, erscheint ein roter Hinweis mit der Zeit der letzten Verbindung.
- **Strom**: aktuell in Watt, heute in kWh (mit Kosten, wenn ein Strompreis eingetragen ist), Verlauf und die letzten 14 Tage
- **CPU**: Auslastung gesamt und je Kern, Takt, Last, Temperatur
- **RAM**: belegt / gesamt, Swap
- **Grafikkarte**: Auslastung, VRAM, Temperatur, Stromaufnahme, Lüfter (NVIDIA über `nvidia-smi`, AMD über sysfs)
- **Speicher**: Belegung je Laufwerk, Lese-/Schreibrate
- **Netzwerk**: Upload/Download
- **Sensoren (wie HWMonitor)**: jedes Bauteil (Prozessor, Mainboard, Grafikkarte, SSD …) mit allen Temperaturen, Spannungen, Lüftern, Leistung und Auslastung – jeweils Aktuell, Min und Max
- **Lüfter**: alle Lüfter mit Live-Drehzahl
- **Lüftersteuerung**: Lüfter auf Automatik lassen oder von Hand hoch- und runterdrehen, mit Mindestdrehzahl und Notfall-Automatik bei Überhitzung
- **Dienste**: systemd-Dienste und Docker-Container (läuft / läuft nicht)
- **Verlauf**: 1 Std, 6 Std, 24 Std, 7 Tage. Lücken in den Linien zeigen, wann der Server aus war.

## Installation auf dem Server

Den Ordner `server-monitor` auf den Server kopieren (oder das Repo klonen), dann:

    cd server-monitor
    sudo ./install.sh

Danach im Browser öffnen: `http://<server-ip>:8085`. Am Handy über „Zum Home-Bildschirm" als App ablegen.

Der Monitor läuft als systemd-Dienst und startet nach einem Neustart automatisch.

    sudo systemctl status server-monitor     # läuft er?
    sudo systemctl restart server-monitor    # nach Änderungen an der config.json
    journalctl -u server-monitor -f          # Meldungen ansehen

Nur ausprobieren ohne Installation: `python3 monitor.py` (braucht `psutil`).

## Einstellungen: `/opt/server-monitor/config.json`

| Schlüssel | Bedeutung |
|---|---|
| `port` | Port der Web-App (Standard 8085) |
| `token` | Zugriffsschlüssel. Leer = jeder im Netz darf zuschauen. Gesetzt = die App fragt einmal danach. |
| `live_interval` | Sekunden zwischen zwei Live-Messungen, also wie oft die App neue Werte zeigt (Standard 1) |
| `interval` | Sekunden zwischen zwei gespeicherten Werten im Verlauf (Standard 5) |
| `services_auto` | Selbst eingerichtete Dienste (in `/etc/systemd/system` und `~/.config/systemd/user`) automatisch anzeigen (Standard an) |
| `service_names` | Eigene Namen für Dienste, z. B. `{"tradingbot": "Trading-Bot"}` |
| `keep_days` | wie viele Tage Verlauf gespeichert werden |
| `price_per_kwh` | Strompreis in Euro, z. B. `0.32` |
| `smart_plug` | Messsteckdose für den echten Gesamtverbrauch, siehe unten |
| `idle_watts` | ohne Steckdose: geschätzte Grundlast (Mainboard, Platten, Netzteil) in Watt |
| `services` | systemd-Dienste, die überwacht werden, z. B. `["ssh", "nginx", "plexmediaserver"]` |
| `docker` | Docker-Container anzeigen (`true`/`false`) |
| `fan_names` | eigene Lüfternamen, z. B. `{"fan2": "Gehäuse hinten"}` |
| `fan_control` | Lüfter in der App steuern (`true`/`false`, Standard aus) |
| `fan_min_percent` / `fan_min_percent_cpu` | Mindestdrehzahl in % (Standard 20 / 35) |
| `fan_failsafe_cpu` / `fan_failsafe_gpu` | ab dieser Temperatur (°C) alle Lüfter zurück auf Automatik (Standard 85 / 95) |

## Mainboard-Sensoren freischalten

CPU- und Gehäuselüfter sowie Mainboard-Spannungen hängen an einem Sensor-Chip, für den Linux nicht immer automatisch einen Treiber lädt. Herausfinden: `sudo dnf install lm_sensors && sudo sensors-detect --auto`. Bei Gigabyte-Boards mit ITE-Chip (z. B. IT8689E):

    echo it87 | sudo tee /etc/modules-load.d/it87.conf
    echo "options it87 ignore_resource_conflict=1" | sudo tee /etc/modprobe.d/it87.conf
    sudo modprobe it87 ignore_resource_conflict=1

## Stromverbrauch: woher kommen die Werte?

1. **Mit Messsteckdose (genau)**: Der ganze Server hängt an einer Shelly- oder Tasmota-Steckdose. Das ist der echte Verbrauch aus der Wand.

        "smart_plug": { "type": "shelly", "url": "http://192.168.1.50" }

   `type`: `shelly` (Shelly Plus/Gen2/Gen3, z. B. Shelly Plug S Plus), `shelly1` (ältere Shelly Gen1), `tasmota`.

2. **Ohne Steckdose (Schätzung)**: CPU-Verbrauch über RAPL (Intel und neuere AMD) plus Grafikkarte über den Treiber. Mainboard, RAM, Festplatten, Lüfter und Netzteilverluste fehlen dabei – mit `idle_watts` lässt sich ein fester Wert dazurechnen.

Der Tagesverbrauch wird aus den Messwerten aufsummiert und in `monitor.db` gespeichert. Gezählt wird nur, solange der Monitor läuft.

## Sicherheit

Der Monitor ist fürs Heimnetz gedacht. Nicht direkt ins Internet freigeben. Für den Zugriff von unterwegs am einfachsten ein VPN wie Tailscale oder WireGuard nutzen und zusätzlich einen `token` setzen.

## Neu starten, Herunterfahren, Einschalten

Oben rechts neben „Online“ sitzt der Knopf ⏻.

- **Neu starten / Herunterfahren** gehen nur, wenn in der `config.json` ein `token` gesetzt ist. Sonst könnte jeder im Netz den PC ausschalten. Vorher gehen die Lüfter zurück auf Automatik.
- **Einschalten**: Ist der PC aus, läuft auch die App nicht. Er wird dann per **Wake-on-LAN** geweckt, von einer WoL-App auf dem Handy (im selben Netz) oder über die FRITZ!Box (Heimnetz → Netzwerk → Gerät → „Computer starten“). Die MAC-Adresse zeigt das Menü an.

Wake-on-LAN einmal einrichten:

1. BIOS (Gigabyte: Entf beim Start): „Wake on LAN“ bzw. „Resume by PCI-E Device“ **an**, „ErP“ **aus**.
2. Linux:

   ```bash
   CON=$(nmcli -t -f NAME,DEVICE c show --active | grep ':eno1$' | cut -d: -f1)
   sudo nmcli c modify "$CON" 802-3-ethernet.wake-on-lan magic
   sudo nmcli c up "$CON"
   ```
