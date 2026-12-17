#!/usr/bin/env python3
"""Server-Monitor: sammelt Messwerte (CPU, RAM, Speicher, GPU, Strom, Dienste)
und liefert sie zusammen mit der Web-App über HTTP aus.

Einzige Abhängigkeit: psutil  (apt install python3-psutil  oder  pip install psutil)
Start:  python3 monitor.py [pfad/zur/config.json]
"""
import glob
import json
import os
import platform
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import psutil

BASE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(BASE, "web")

DEFAULTS = {
    "bind": "0.0.0.0",
    "port": 8085,
    "token": "",              # leer = kein Passwort; sonst muss die App diesen Schlüssel senden
    "live_interval": 1,       # Sekunden zwischen zwei Live-Messungen (was die App anzeigt)
    "interval": 5,            # Sekunden zwischen zwei gespeicherten Messungen (Verlauf)
    "keep_days": 14,          # wie lange der Verlauf gespeichert bleibt
    "db": os.path.join(BASE, "monitor.db"),
    "price_per_kwh": 0.0,     # z. B. 0.32 -> Kosten in Euro werden angezeigt
    "smart_plug": None,       # {"type": "shelly"|"shelly1"|"tasmota", "url": "http://192.168.1.50"}
    # Schätzung ohne Messsteckdose (Linux misst von selbst nur den Prozessor):
    "idle_watts": None,       # Mainboard, RAM, SSD/HDD, Lüfter in Watt; None = automatisch (Desktop 30, Laptop 8)
    "gpu_watts": None,        # Grafikkarte ohne eigene Strommessung: {"idle": 27, "max": 151}; None = 20 / 150
    "psu_efficiency": 0.85,   # Wirkungsgrad des Netzteils (Verluste kommen obendrauf)
    "services": [],           # systemd-Dienste, z. B. ["ssh", "docker", "nginx"]
    "services_auto": True,    # selbst eingerichtete Dienste (/etc/systemd/system, Benutzer-Dienste) automatisch zeigen
    "service_names": {},      # eigene Namen, z. B. {"tradingbot.service": "Trading-Bot"}
    "fan_names": {},          # eigene Lüfternamen, z. B. {"fan2": "Gehäuse hinten"}
    "fan_control": False,     # Lüfter aus der App steuern (true = erlaubt)
    "fan_min_percent": 20,    # kein Lüfter darf manuell langsamer laufen
    "fan_min_percent_cpu": 35,
    "fan_failsafe_cpu": 85,   # ab dieser CPU-Temperatur (°C) alle Lüfter zurück auf Automatik
    "fan_failsafe_gpu": 95,   # dito für die Grafikkarte
    "docker": True,           # Docker-Container anzeigen, falls Docker installiert ist
    # Woher der Update-Knopf neue Versionen holt (öffentliches GitHub-Repo)
    "update_repo": "Tohrabusiness/abbuchungen",
    "update_branch": "claude/brave-franklin-jqm8xn",
    "update_path": "server-monitor",
}


def load_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def run(cmd, timeout=4):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return out.stdout if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def read_file(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- Strom

class Rapl:
    """CPU-Paketleistung über Intel/AMD RAPL (/sys/class/powercap). Braucht root."""

    def __init__(self):
        self.zones = []
        root = "/sys/class/powercap"
        if os.path.isdir(root):
            for name in sorted(os.listdir(root)):
                # nur Pakete (intel-rapl:0), keine Unterzonen (intel-rapl:0:0)
                if name.startswith("intel-rapl:") and name.count(":") == 1:
                    p = os.path.join(root, name)
                    if read_file(os.path.join(p, "energy_uj")) is not None:
                        self.zones.append(p)
        self.last = None

    def watts(self):
        if not self.zones:
            return None
        now = time.monotonic()
        vals = []
        for z in self.zones:
            e = num(read_file(os.path.join(z, "energy_uj")))
            m = num(read_file(os.path.join(z, "max_energy_range_uj"))) or 2 ** 32
            vals.append((e, m))
        last, self.last = self.last, (now, vals)
        if last is None or any(e is None for e, _ in vals):
            return None
        dt = now - last[0]
        if dt <= 0:
            return None
        total = 0.0
        for (e, m), (e0, _) in zip(vals, last[1]):
            d = e - e0
            if d < 0:  # Zähler übergelaufen
                d += m
            total += d / 1e6 / dt
        return round(total, 1)


def smart_plug_watts(plug):
    """Gesamtverbrauch an der Steckdose (Shelly Gen2/Plus, Shelly Gen1, Tasmota)."""
    if not plug or not plug.get("url"):
        return None
    url = plug["url"].rstrip("/")
    kind = plug.get("type", "shelly")
    try:
        if kind == "tasmota":
            data = json.load(urllib.request.urlopen(url + "/cm?cmnd=Status%208", timeout=3))
            return num(data["StatusSNS"]["ENERGY"]["Power"])
        if kind == "shelly1":
            data = json.load(urllib.request.urlopen(url + "/status", timeout=3))
            return num(data["meters"][0]["power"])
        data = json.load(urllib.request.urlopen(url + "/rpc/Switch.GetStatus?id=0", timeout=3))
        return num(data["apower"])
    except Exception:
        return None


# ---------------------------------------------------------------- Grafikkarte

def gpus_nvidia():
    if not shutil.which("nvidia-smi"):
        return []
    fields = "index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit,fan.speed"
    out = run(["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"])
    res = []
    for line in (out or "").strip().splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) < 9:
            continue
        res.append({
            "name": p[1], "vendor": "NVIDIA", "slot": f"nvidia{p[0]}",
            "util": num(p[2]),
            "mem_used": (num(p[3]) or 0) * 1024 * 1024,
            "mem_total": (num(p[4]) or 0) * 1024 * 1024,
            "temp": num(p[5]), "power": num(p[6]), "power_limit": num(p[7]), "fan": num(p[8]),
        })
    return res


VENDORS = {"0x1002": "AMD", "0x8086": "Intel", "0x10de": "NVIDIA"}
_pci_names = {}


def pci_name(slot, fallback):
    """Klarname der Karte über lspci, z. B. "Navi 23 [Radeon RX 6600]"."""
    if slot not in _pci_names:
        name = None
        out = run(["lspci", "-vmm", "-s", slot]) if shutil.which("lspci") else None
        info = dict(l.split(":\t", 1) for l in (out or "").splitlines() if ":\t" in l)
        if info.get("Device"):
            vendor = info.get("Vendor", "")
            if "AMD" in vendor or "Advanced Micro" in vendor:
                vendor = "AMD"
            vendor = vendor.replace(" Corporation", "").replace(", Inc.", "").strip()
            name = f"{vendor} {info['Device']}".strip()
        _pci_names[slot] = name or fallback
    return _pci_names[slot]


_RT = re.compile(r"gpu ([\d.]+)%.*?vram ([\d.]+)% ([\d.]+)mb")


_rt_latest = {}   # slot -> (Zeit, Zeile) der letzten radeontop-Ausgabe
_rt_threads = {}


def _radeontop_stream(slot, bus):
    """radeontop läuft dauerhaft und schreibt jede Sekunde eine Zeile. So kostet eine
    Messung keine Sekunde Wartezeit, und die App kann jede Sekunde neue Werte zeigen."""
    cmd = ["radeontop", "-d", "-"] + (["-b", bus] if bus else [])
    while True:
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            for line in p.stdout:
                if "gpu" in line:
                    _rt_latest[slot] = (time.monotonic(), line)
            p.wait()
        except OSError:
            pass
        time.sleep(10)  # abgestürzt oder nicht startbar: später neu versuchen


def radeontop(slot):
    """Auslastung und VRAM für ältere AMD-Karten (Treiber "radeon", z. B. HD 5000/6000/7000),
    die das nicht selbst melden. Braucht das Paket radeontop und root."""
    if not shutil.which("radeontop"):
        return None
    bus = slot.split(":")[1] if slot.count(":") >= 2 else None
    if slot not in _rt_threads:
        t = threading.Thread(target=_radeontop_stream, args=(slot, bus), daemon=True)
        t.start()
        _rt_threads[slot] = t
        for _ in range(30):  # beim ersten Mal kurz auf die erste Zeile warten
            if slot in _rt_latest:
                break
            time.sleep(0.1)
    at, line = _rt_latest.get(slot, (0, ""))
    m = _RT.search(line) if time.monotonic() - at < 10 else None
    if not m:
        return None
    util, vram_pct, vram_mb = (float(x) for x in m.groups())
    used = vram_mb * 1024 * 1024
    total = used / (vram_pct / 100) if vram_pct > 0 else None
    return util, used, total


def gpus_sysfs(skip_nvidia):
    """Alle Grafikkarten aus /sys/class/drm, mit dem, was der Treiber hergibt."""
    res = []
    base = "/sys/class/drm"
    if not os.path.isdir(base):
        return res
    seen = set()
    for card in sorted(os.listdir(base)):
        if not card.startswith("card") or "-" in card:
            continue
        dev = os.path.join(base, card, "device")
        vendor = VENDORS.get(read_file(os.path.join(dev, "vendor")))
        slot = os.path.basename(os.path.realpath(dev))
        if not vendor or slot in seen or (vendor == "NVIDIA" and skip_nvidia):
            continue
        seen.add(slot)
        busy = num(read_file(os.path.join(dev, "gpu_busy_percent")))
        used = num(read_file(os.path.join(dev, "mem_info_vram_used")))
        total = num(read_file(os.path.join(dev, "mem_info_vram_total")))
        temp = power = fan = fan_pct = None
        hw = os.path.join(dev, "hwmon")
        if os.path.isdir(hw):
            for h in os.listdir(hw):
                hp = os.path.join(hw, h)
                t = num(read_file(os.path.join(hp, "temp1_input")))
                temp = t / 1000 if t is not None else temp
                pw = num(read_file(os.path.join(hp, "power1_average")) or read_file(os.path.join(hp, "power1_input")))
                power = round(pw / 1e6, 1) if pw is not None else power
                rpm = num(read_file(os.path.join(hp, "fan1_input")))
                fan = rpm if rpm is not None else fan
                pwm = num(read_file(os.path.join(hp, "pwm1")))
                if pwm is not None and fan_pct is None:
                    fan_pct = round(pwm / 255 * 100)
        hint = None
        if vendor == "AMD" and busy is None:
            rt = radeontop(slot)
            if rt:
                busy, used, total = rt
            else:
                hint = ("Auslastung und VRAM fehlen: Diese ältere AMD-Karte meldet sie nicht selbst. "
                        "Fedora: sudo dnf install radeontop – danach zeigt die App beides an.")
        if vendor == "NVIDIA":
            hint = ("Auslastung und VRAM fehlen: Der NVIDIA-Treiber mit nvidia-smi ist nicht installiert. "
                    "Fedora: sudo dnf install akmod-nvidia xorg-x11-drv-nvidia-cuda (RPM Fusion), dann neu starten.")
        elif vendor == "Intel" and busy is None:
            hint = "Intel-Grafik meldet keine Auslastung an das System."
        res.append({
            "name": pci_name(slot, f"{vendor} GPU ({card})"), "vendor": vendor, "slot": slot,
            "util": busy, "mem_used": used, "mem_total": total,
            "temp": temp, "power": power, "power_limit": None, "fan": fan_pct, "fan_rpm": fan,
            "hint": hint,
        })
    # Karten mit Messwerten zuerst (dedizierte Karte vor der Prozessorgrafik)
    res.sort(key=lambda g: (g["util"] is None and g["temp"] is None, g["vendor"] == "Intel"))
    return res


# ---------------------------------------------------------------- Sensoren (wie HWMonitor)

SENSOR_RE = re.compile(r"^(temp|in|fan|power)(\d+)_(input|average)$")
KIND = {"temp": ("temp", "Temperaturen", "°C"), "in": ("volt", "Spannungen", "V"),
        "fan": ("fan", "Lüfter", "U/min"), "power": ("power", "Leistung", "W")}
GROUP_ORDER = ["temp", "power", "load", "clock", "volt", "fan"]
GROUP_TITLE = {"temp": "Temperaturen", "power": "Leistung", "load": "Auslastung", "clock": "Takt",
               "volt": "Spannungen", "fan": "Lüfter"}
CHIP_DEFAULT = {"gigabyte_wmi": "Mainboard-Sensor", "acpitz": "ACPI-Zone", "coretemp": "Kern",
                "nvme": "Sensor", "drivetemp": "Laufwerk"}


def board_name():
    v = (read_file("/sys/class/dmi/id/board_vendor") or "").replace(" Technology Co., Ltd.", "").replace(" Co., Ltd.", "")
    return f"{v} {read_file('/sys/class/dmi/id/board_name') or ''}".strip()


def classify(chip, dev):
    """Ordnet einen hwmon-Chip einem Bauteil zu: (Schlüssel, Bauteil, Modell, Reihenfolge)."""
    if chip in ("coretemp", "k10temp", "zenpower"):
        return "cpu", "Prozessor", cpu_model(), 0
    if chip.startswith(BOARD_CHIPS) or chip in ("gigabyte_wmi", "acpitz") or chip.startswith("pch_"):
        return "board", "Mainboard", board_name(), 1
    if chip.startswith(GPU_CHIPS):
        slot = os.path.basename(dev or "")
        return f"gpu:{slot}", "Grafikkarte", pci_name(slot, chip), 2
    if chip == "nvme":
        model = read_file(os.path.join(dev or "", "model")) or ""
        return f"disk:{dev}", "SSD", model, 3
    if chip == "drivetemp":
        model = " ".join(filter(None, (read_file(os.path.join(dev or "", f)) for f in ("vendor", "model"))))
        return f"disk:{dev}", "Festplatte", model, 3
    if chip.startswith("iwlwifi") or "wifi" in chip:
        return "wifi", "WLAN", "", 4
    return f"other:{chip}", chip, "", 5


def read_hwmon(names, base="/sys/class/hwmon"):
    comps = {}
    if not os.path.isdir(base):
        return comps
    gigabyte = "gigabyte" in (read_file("/sys/class/dmi/id/board_vendor") or "").lower()
    for hw in sorted(os.listdir(base), key=lambda x: int(re.sub(r"\D", "", x) or 0)):
        p = os.path.join(base, hw)
        chip = read_file(os.path.join(p, "name")) or hw
        try:
            files = set(os.listdir(p))
        except OSError:
            continue
        dev = os.path.realpath(os.path.join(p, "device")) if "device" in files else None
        key, comp, model, order = classify(chip, dev)
        c = comps.setdefault(key, {"id": key, "name": comp, "model": model, "order": order, "items": []})
        def natural(x):
            m = re.match(r"([a-z]+)(\d+)", x)
            return (m.group(1), int(m.group(2)), x) if m else (x, 0, x)

        for f in sorted(files, key=natural):
            m = SENSOR_RE.match(f)
            if not m:
                continue
            kind, n, typ = m.group(1), int(m.group(2)), m.group(3)
            if kind == "power" and typ == "input" and f"power{n}_average" in files:
                continue
            raw = num(read_file(os.path.join(p, f)))
            if raw is None:
                continue
            group, _, unit = KIND[kind]
            if kind == "temp":
                v = raw / 1000
                if v <= -40 or v >= 127:  # unbelegter Fühler
                    continue
                default = f"{CHIP_DEFAULT.get(chip, 'Sensor')} {n}" if chip != "coretemp" else f"Sensor {n}"
                if chip.startswith(("it87", "it86", "it88", "nct", "f71", "w83")):
                    default = f"Systemsensor {n} (Board-Chip)"
                if chip.startswith(GPU_CHIPS):
                    default = "Grafikchip" if n == 1 else f"Sensor {n}"
                if chip == "nvme" and n == 1:
                    default = "Gesamt"
                label = read_file(os.path.join(p, f"temp{n}_label"))
                if label == "Composite":
                    label = "Gesamt"
                if label:
                    label = re.sub(r"^Package id (\d+)", lambda m: "CPU-Paket" if m.group(1) == "0" else f"CPU-Paket {m.group(1)}", label)
                    label = re.sub(r"^Core (\d+)", r"Kern \1", label).replace("Tctl", "CPU (Tctl)").replace("Tdie", "CPU (Tdie)")
                label = label or default
                if chip == "pch_cometlake" or chip.startswith("pch_"):
                    label = "Chipsatz"
            elif kind == "in":
                v = raw / 1000
                label = read_file(os.path.join(p, f"in{n}_label")) or f"Spannung IN{n}"
            elif kind == "fan":
                v = raw
                label = fan_label(p, chip, n, "Mainboard" if key == "board" else "", names, gigabyte) or f"Lüfter {n}"
            else:
                v = raw / 1e6
                label = read_file(os.path.join(p, f"power{n}_label")) or "Leistungsaufnahme"
            c["items"].append({"key": f"{key}/{chip}/{f}", "group": group, "name": label, "value": round(v, 3), "unit": unit})
    return comps


def build_sensors(cfg, cpu_pct, freq, cpu_w, gpus, minmax):
    comps = read_hwmon(cfg.get("fan_names") or {})
    cpu = comps.setdefault("cpu", {"id": "cpu", "name": "Prozessor", "model": cpu_model(), "order": 0, "items": []})
    if cpu_w is not None:
        cpu["items"].append({"key": "cpu/power", "group": "power", "name": "Leistungsaufnahme (Paket)", "value": cpu_w, "unit": "W"})
    cpu["items"].append({"key": "cpu/load", "group": "load", "name": "Auslastung", "value": cpu_pct, "unit": "%"})
    if freq:
        cpu["items"].append({"key": "cpu/clock", "group": "clock", "name": "Takt", "value": round(freq.current), "unit": "MHz"})
    for g in gpus:
        key = f"gpu:{g.get('slot')}"
        c = comps.setdefault(key, {"id": key, "name": "Grafikkarte", "model": g["name"], "order": 2, "items": []})
        c["model"] = g["name"]
        have = {i["group"] for i in c["items"]}
        if "temp" not in have and g.get("temp") is not None:
            c["items"].append({"key": f"{key}/temp", "group": "temp", "name": "Grafikchip", "value": g["temp"], "unit": "°C"})
        if "power" not in have and g.get("power") is not None:
            c["items"].append({"key": f"{key}/power", "group": "power", "name": "Leistungsaufnahme", "value": g["power"], "unit": "W"})
        if g.get("util") is not None:
            c["items"].append({"key": f"{key}/load", "group": "load", "name": "Grafikchip", "value": g["util"], "unit": "%"})
        if g.get("mem_total"):
            c["items"].append({"key": f"{key}/vram", "group": "load", "name": "Grafikspeicher (VRAM)",
                               "value": round(100 * g["mem_used"] / g["mem_total"], 1), "unit": "%"})
        if g.get("fan") is not None:
            c["items"].append({"key": f"{key}/fanpct", "group": "fan", "name": "Lüfterstufe", "value": g["fan"], "unit": "%"})
    out = []
    for c in sorted(comps.values(), key=lambda c: (c["order"], c["name"], c["model"])):
        if not c["items"]:
            continue
        groups = []
        for gk in GROUP_ORDER:
            items = [i for i in c["items"] if i.get("group") == gk]
            for i in items:  # Min/Max seit dem Start des Monitors (oder dem letzten Zurücksetzen)
                mm = minmax.setdefault(i["key"], [i["value"], i["value"]])
                mm[0], mm[1] = min(mm[0], i["value"]), max(mm[1], i["value"])
                i["min"], i["max"] = mm
                i.pop("group")
            if items:
                groups.append({"type": gk, "title": GROUP_TITLE[gk], "items": items})
        out.append({"id": c["id"], "name": c["name"], "model": c["model"], "groups": groups})
    return out


# ---------------------------------------------------------------- Lüftersteuerung

STATE_FILE = os.path.join(BASE, "fan_state.json")


def write_file(path, value):
    with open(path, "w") as f:
        f.write(str(value))


class FanControl:
    """Steuert Lüfter über /sys/class/hwmon/*/pwmN. Merkt sich den ursprünglichen Modus
    (meist Automatik) und stellt ihn bei Überhitzung, Beenden und Neustart wieder her."""

    def __init__(self, cfg, base="/sys/class/hwmon"):
        self.cfg = cfg
        self.base = base
        self.lock = threading.Lock()
        self.original = {}   # pwm-Pfad -> {"enable": …, "pwm": …} so, wie es vor dem ersten Eingriff war
        self.notice = None
        self.notice_at = 0
        self.applied = {}    # pwm-Pfad -> was die App zuletzt geschrieben hat, für die Selbstkontrolle
        # Nach Absturz oder Neustart: alles, was noch manuell steht, zurück auf Automatik
        try:
            with open(STATE_FILE) as f:
                self.original = json.load(f)
        except (OSError, ValueError):
            pass
        if self.original:
            self.restore_all("Monitor neu gestartet")
            self.notice = None

    def save(self):
        try:
            if self.original:
                with open(STATE_FILE, "w") as f:
                    json.dump(self.original, f)
            elif os.path.exists(STATE_FILE):
                os.remove(STATE_FILE)
        except OSError:
            pass

    def channels(self, names=None):
        res = []
        if not os.path.isdir(self.base):
            return res
        gigabyte = "gigabyte" in (read_file("/sys/class/dmi/id/board_vendor") or "").lower()
        for hw in sorted(os.listdir(self.base), key=lambda x: int(re.sub(r"\D", "", x) or 0)):
            p = os.path.join(self.base, hw)
            chip = read_file(os.path.join(p, "name")) or hw
            try:
                files = set(os.listdir(p))
            except OSError:
                continue
            for f in sorted(files):
                m = re.match(r"^pwm(\d+)$", f)
                if not m or f"{f}_enable" not in files:
                    continue
                n = int(m.group(1))
                path = os.path.join(p, f)
                if not (os.access(path, os.W_OK) and os.access(path + "_enable", os.W_OK)):
                    continue
                group = ("Grafikkarte" if chip.startswith(GPU_CHIPS)
                         else "Mainboard" if chip.startswith(BOARD_CHIPS) else chip)
                name = fan_label(p, chip, n, group, names or {}, gigabyte) or f"Lüfter {n}"
                is_cpu = "cpu" in name.lower()
                enable = num(read_file(path + "_enable"))
                pwm = num(read_file(path))
                # "Manuell" heißt: die App steuert ihn. Alles andere ist die Einstellung aus dem BIOS.
                mode = "manual" if path in self.original else "auto"
                rpm = num(read_file(os.path.join(p, f"fan{n}_input")))
                problem = self.diagnose(path, enable, pwm, rpm) if mode == "manual" else None
                res.append({
                    "id": f"{chip}/{hw}/{f}", "path": path, "chip": chip, "group": group, "name": name,
                    "mode": mode, "pct": round(pwm / 255 * 100) if pwm is not None else None, "rpm": rpm,
                    "min_pct": self.cfg["fan_min_percent_cpu"] if is_cpu else self.cfg["fan_min_percent"],
                    "problem": problem,
                })
        return res

    def set(self, fan_id, mode, pct=None):
        ch = next((c for c in self.channels(self.cfg.get("fan_names")) if c["id"] == fan_id), None)
        if not ch:
            raise ValueError("Lüfter nicht gefunden")
        path = ch["path"]
        with self.lock:
            if mode == "auto":
                self.applied.pop(path, None)
                if path in self.original:
                    self.restore(path, self.original.pop(path))
            elif mode == "manual":
                pct = max(ch["min_pct"], min(100, float(pct)))
                if path not in self.original:  # Zustand vor dem ersten Eingriff merken
                    self.original[path] = {"enable": num(read_file(path + "_enable")), "pwm": num(read_file(path))}
                value = round(pct / 100 * 255)
                before = num(read_file(path))  # Stufe direkt vor diesem Schritt (0–255)
                try:
                    write_file(path + "_enable", 1)
                    write_file(path, value)
                except OSError as e:
                    raise OSError(f"Der Treiber lehnt die Einstellung ab ({e.strerror or e}). "
                                  "Im BIOS den Lüfter auf „Manual“ bzw. PWM stellen und neu versuchen.")
                self.applied[path] = {"rpm0": ch["rpm"], "pwm0": before, "pwm": value, "at": time.time()}
            else:
                raise ValueError("Unbekannter Modus")
            self.save()

    def diagnose(self, path, enable, pwm, rpm):
        """Prüft ein paar Sekunden nach dem Verstellen, ob der Lüfter wirklich reagiert."""
        a = self.applied.get(path)
        if not a or "at" not in a:
            return None
        age = time.time() - a["at"]
        if rpm == 0:
            return "Dieser Anschluss meldet 0 U/min: Hier steckt vermutlich kein Lüfter."
        # Der Treiber liest den Chip nur etwa alle 1,5 s neu aus, deshalb erst nach 4 s prüfen
        if age > 4 and (enable != 1 or (pwm is not None and abs(pwm - a["pwm"]) > 5)):
            return ("Das Mainboard überschreibt die Einstellung sofort wieder (BIOS-Lüftersteuerung „Smart Fan“). "
                    "Im BIOS für diesen Lüfter „Manual“ wählen oder Smart Fan ausschalten.")
        pwm0, rpm0 = a.get("pwm0"), a.get("rpm0")
        if age > 4 and pwm0 is not None and abs(a["pwm"] - pwm0) <= 8:
            return (f"Der Lüfter lief schon vorher mit {round(pwm0 / 255 * 100)} %, deshalb ändert sich nichts. "
                    "Zum Testen den Regler deutlich weiter runter oder hoch schieben.")
        if age > 10 and rpm is not None and rpm0 and pwm0 is not None and abs(a["pwm"] - pwm0) > 50 \
                and abs(rpm - rpm0) < max(120, rpm0 * 0.08):
            return (f"Die Drehzahl bleibt bei etwa {rpm0:.0f} U/min. Meist ist im BIOS der Anschluss auf "
                    "„Voltage/DC“ statt „PWM“ gestellt (oder umgekehrt), oder der Lüfter hat nur 3 Pins.")
        return None

    @staticmethod
    def restore(path, orig):
        """Stellt Modus und Stufe genau so wieder her, wie sie vor dem Eingriff waren."""
        if not isinstance(orig, dict):  # Statusdatei einer älteren Version
            orig = {"enable": orig, "pwm": None}
        enable = int(orig["enable"]) if orig.get("enable") is not None else 2
        write_file(path + "_enable", enable)
        if enable == 1 and orig.get("pwm") is not None:  # BIOS hatte eine feste Stufe eingestellt
            write_file(path, int(orig["pwm"]))
        if num(read_file(path + "_enable")) != enable:
            raise OSError("Der Treiber hat die ursprüngliche Lüftereinstellung nicht übernommen")

    def restore_all(self, reason):
        with self.lock:
            for path, orig in list(self.original.items()):
                try:
                    self.restore(path, orig)
                except OSError:
                    pass
            if self.original:
                self.notice = f"Alle Lüfter zurück auf Automatik: {reason}"
                self.notice_at = time.time()
            self.original = {}
            self.applied = {}
            self.save()

    def check(self, cpu_temp, gpus):
        """Notfall: bei zu hoher Temperatur sofort alles zurück auf Automatik."""
        if not self.original:
            return
        if cpu_temp is not None and cpu_temp >= self.cfg["fan_failsafe_cpu"]:
            self.restore_all(f"CPU {cpu_temp:.0f} °C erreicht")
        hot = [g for g in gpus if g.get("temp") is not None and g["temp"] >= self.cfg["fan_failsafe_gpu"]]
        if hot:
            self.restore_all(f"Grafikkarte {hot[0]['temp']:.0f} °C erreicht")

    def status(self):
        enabled = bool(self.cfg.get("fan_control"))
        chans = self.channels(self.cfg.get("fan_names")) if enabled else []
        for c in chans:
            c.pop("path")
        notice = self.notice if self.notice and time.time() - self.notice_at < 600 else None
        return {"enabled": enabled, "channels": chans, "notice": notice,
                "failsafe_cpu": self.cfg["fan_failsafe_cpu"], "failsafe_gpu": self.cfg["fan_failsafe_gpu"]}


FANCTL = None


# ---------------------------------------------------------------- Programme

_unit_desc = {}


SERVICE_NAMES = {}  # aus der config: eigene Namen für Dienste


def pretty_unit(unit):
    """tradingbot-signal-worker.service -> "Tradingbot Signal Worker"."""
    base = re.sub(r"\.(service|timer)$", "", unit)
    return " ".join(w[:1].upper() + w[1:] for w in re.split(r"[-_.@]+", base) if w)


def unit_description(unit, user=None):
    """Klartext-Name eines systemd-Dienstes, z. B. "OH/WW Pruefung".
    Reihenfolge: eigener Name aus der config, dann die Beschreibung im Dienst, dann der hübsch gemachte Dateiname."""
    full = unit if "." in unit else unit + ".service"
    for k in (unit, full, full.rsplit(".", 1)[0]):
        if k in SERVICE_NAMES:
            return SERVICE_NAMES[k]
    key = (unit, user)
    if key not in _unit_desc:
        cmd = ["systemctl"] + (["--user", "-M", f"{user}@"] if user else []) + ["show", "-p", "Description", "--value", unit]
        out = (run(cmd) or "").strip() if shutil.which("systemctl") else ""
        # Manche Dienste beschreiben sich nur mit ihrem Dateinamen: dann lieber hübsch machen
        if not out or out.lower() in (full.lower(), full.rsplit(".", 1)[0].lower()):
            out = pretty_unit(unit) if user or os.path.exists(f"/etc/systemd/system/{full}") else out
        _unit_desc[key] = out
    return _unit_desc[key]


FRIENDLY = {"obs": "OBS Studio", "firefox": "Firefox", "chrome": "Google Chrome", "chromium": "Chromium",
            "code": "VS Code", "gnome-shell": "GNOME-Oberfläche", "Xwayland": "Xwayland", "nautilus": "Dateien",
            "python3": "Python", "node": "Node.js", "java": "Java", "mariadbd": "MariaDB", "mysqld": "MySQL",
            "httpd": "Apache", "php-fpm": "PHP", "dockerd": "Docker", "containerd": "Docker (containerd)",
            "ptyxis": "Terminal", "gnome-terminal-server": "Terminal", "Discord": "Discord", "spotify": "Spotify",
            "thunderbird": "Thunderbird", "telegram-desktop": "Telegram", "kworker": "Linux-Kernel"}


class ProcWatcher:
    """Was verbraucht gerade CPU und RAM? Fasst Prozesse nach Dienst, Container oder Programm zusammen."""

    def __init__(self):
        self.groups = {}       # pid -> (Schlüssel, Name, Art)
        self.docker_names = {}
        self.docker_at = 0
        self.ncpu = psutil.cpu_count() or 1

    def docker_name(self, cid):
        if time.time() - self.docker_at > 60 and shutil.which("docker"):
            out = run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"]) or ""
            self.docker_names = dict(l.split(" ", 1) for l in out.splitlines() if " " in l)
            self.docker_at = time.time()
        return self.docker_names.get(cid)

    def group_of(self, pid, name):
        cg = read_file(f"/proc/{pid}/cgroup") or ""
        path = cg.splitlines()[-1].split("::", 1)[-1] if cg else ""
        parts = path.split("/")
        if "system.slice" in parts:
            for part in parts:
                if part.startswith("docker-") and part.endswith(".scope"):
                    cid = part[7:-6]
                    return f"docker:{cid}", self.docker_name(cid) or f"Container {cid[:12]}", "Docker"
            for part in parts:
                if part == "server-monitor.service":
                    return "svc:server-monitor", "Server-Monitor (diese App)", "Dienst"
                if part.endswith(".service"):
                    unit = part[:-8]
                    return f"svc:{unit}", unit_description(unit) or unit, "Dienst"
        base = name.split("/")[0]
        if base.startswith("kworker"):
            base = "kworker"
        return f"p:{base}", FRIENDLY.get(base, base), "Programm"

    def top(self, limit=25):
        agg = {}
        seen = set()
        for p in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent"]):
            info = p.info
            pid = info["pid"]
            seen.add(pid)
            mem = info["memory_info"].rss if info.get("memory_info") else 0
            cpu = info.get("cpu_percent") or 0
            if not mem and not cpu:
                continue
            if pid not in self.groups:
                self.groups[pid] = self.group_of(pid, info.get("name") or "?")
            key, label, kind = self.groups[pid]
            g = agg.setdefault(key, {"name": label, "kind": kind, "cpu": 0.0, "mem": 0, "count": 0})
            g["cpu"] += cpu / self.ncpu
            g["mem"] += mem
            g["count"] += 1
        for pid in list(self.groups):  # beendete Prozesse vergessen
            if pid not in seen:
                del self.groups[pid]
        items = list(agg.values())
        for g in items:
            g["cpu"] = round(g["cpu"], 1)
        by_cpu = sorted(items, key=lambda g: -g["cpu"])[:limit]
        by_mem = sorted(items, key=lambda g: -g["mem"])[:limit]
        out = {id(g): g for g in by_cpu + by_mem}
        return list(out.values())


# ---------------------------------------------------------------- Dienste

# Gigabyte verdrahtet die ITE-Lüfteranschlüsse immer gleich
GIGABYTE_FANS = {1: "CPU-Lüfter (CPU_FAN)", 2: "Gehäuselüfter (SYS_FAN1)", 3: "Gehäuselüfter 2 (SYS_FAN2)",
                 4: "Gehäuselüfter 3 (SYS_FAN3)", 5: "CPU-Lüfter 2 (CPU_OPT)"}
TEMP_CHIPS = {"coretemp": "CPU", "k10temp": "CPU", "zenpower": "CPU", "radeon": "Grafikkarte",
              "amdgpu": "Grafikkarte", "nvme": "SSD", "acpitz": "ACPI", "gigabyte_wmi": "Mainboard",
              "it8689": "Mainboard-Chip", "pch_cometlake": "Chipsatz"}
GPU_CHIPS = ("radeon", "amdgpu", "nouveau", "i915", "xe")
BOARD_CHIPS = ("it87", "it86", "it88", "nct6", "nct7", "f71", "w83", "asus", "gigabyte", "dell", "thinkpad", "applesmc")


def fan_label(p, chip, n, group, names, gigabyte):
    label = read_file(os.path.join(p, f"fan{n}_label"))
    if not label and group == "Grafikkarte":
        return "Grafikkarten-Lüfter" if n == 1 else f"Grafikkarten-Lüfter {n}"
    if group == "Mainboard":
        label = names.get(f"{chip}/fan{n}") or names.get(f"fan{n}") or label
        if not label and gigabyte and chip.startswith("it8"):
            label = GIGABYTE_FANS.get(n)
    return label


def fans(base="/sys/class/hwmon", names=None):
    """Alle Lüfter aus /sys/class/hwmon: Drehzahl (U/min) und, falls vorhanden, Steuerstufe (PWM in %).
    names: eigene Namen aus der Config, z. B. {"fan2": "Gehäuse hinten"} oder {"it8689/fan2": "…"}."""
    res = []
    names = names or {}
    gigabyte = "gigabyte" in (read_file("/sys/class/dmi/id/board_vendor") or "").lower()
    if not os.path.isdir(base):
        return res
    for hw in sorted(os.listdir(base), key=lambda x: int(re.sub(r"\D", "", x) or 0)):
        p = os.path.join(base, hw)
        chip = read_file(os.path.join(p, "name")) or hw
        try:
            files = set(os.listdir(p))
        except OSError:
            continue
        nums = sorted({int(m.group(1)) for f in files for m in [re.match(r"(?:fan|pwm)(\d+)(?:_input)?$", f)] if m})
        group = ("Grafikkarte" if chip.startswith(GPU_CHIPS)
                 else "Mainboard" if chip.startswith(BOARD_CHIPS) else chip)
        for n in nums:
            rpm = num(read_file(os.path.join(p, f"fan{n}_input"))) if f"fan{n}_input" in files else None
            pwm = num(read_file(os.path.join(p, f"pwm{n}"))) if f"pwm{n}" in files else None
            if rpm is None and pwm is None:
                continue
            label = fan_label(p, chip, n, group, names, gigabyte)
            res.append({"group": group, "chip": chip, "name": label or f"Lüfter {n}",
                        "rpm": rpm, "pct": round(pwm / 255 * 100) if pwm is not None else None})
    return res


def has_battery():
    return any(n.startswith("BAT") for n in os.listdir("/sys/class/power_supply")) \
        if os.path.isdir("/sys/class/power_supply") else False


def own_services():
    """Selbst eingerichtete Dienste finden, z. B. von einem Trading-Bot: alle Dienst-Dateien in
    /etc/systemd/system und in den Benutzer-Ordnern ~/.config/systemd/user. Paket-Dienste aus
    /usr/lib (Apache, MariaDB …) gehören nicht dazu, die kommen über "services" in der config."""
    found = []
    places = [("/etc/systemd/system", None)]
    for home in glob.glob("/home/*") + ["/root"]:
        places.append((os.path.join(home, ".config/systemd/user"), os.path.basename(home)))
    for d, user in places:
        try:
            files = os.listdir(d)
        except OSError:
            continue
        for f in sorted(files):
            p = os.path.join(d, f)
            # Verknüpfungen sind Aliase oder abgeschaltete Dienste, "@"-Vorlagen sind keine echten Dienste
            if not f.endswith(".service") or "@" in f or os.path.islink(p) or not os.path.isfile(p):
                continue
            if f == "server-monitor.service":
                continue
            timer = f[:-8] + ".timer"
            try:
                age = time.time() - os.path.getmtime(p)
            except OSError:
                age = None
            found.append({"unit": f, "user": user, "timer": timer if os.path.exists(os.path.join(d, timer)) else None,
                          "new": age is not None and age < 7 * 86400})
    return found


def services_status(names, docker, auto=True):
    res = []
    def unit_state(n, user=None):
        base = ["systemctl"] + (["--user", "-M", f"{user}@"] if user else [])
        try:  # is-active liefert bei "inactive" einen Exitcode != 0, daher nicht run()
            load = subprocess.run(base + ["show", "-p", "LoadState", "--value", n],
                                  capture_output=True, text=True, timeout=4).stdout.strip()
            if load == "not-found":
                return None
            r = subprocess.run(base + ["is-active", n], capture_output=True, text=True, timeout=4)
            return r.stdout.strip() or "unbekannt"
        except (OSError, subprocess.SubprocessError):
            return "unbekannt"

    alias = {"ssh": "sshd", "sshd": "ssh"}  # Debian/Ubuntu: ssh, Fedora/Arch: sshd
    for n in names:
        state = unit_state(n)
        if state is None and n in alias and unit_state(alias[n]) is not None:
            n = alias[n]
            state = unit_state(n)
        if state is None:
            state = "nicht installiert"
        res.append({"name": n, "kind": "systemd", "ok": state == "active", "state": state,
                    "desc": unit_description(n) if state != "nicht installiert" else ""})
    if auto and shutil.which("systemctl"):
        have = {x["name"] if x["name"].endswith(".service") else x["name"] + ".service" for x in res}
        for s in own_services():
            if s["unit"] in have:
                continue
            state = unit_state(s["unit"], s["user"])
            if state is None:
                continue
            ok = state == "active"
            if s["timer"] and not ok:  # läuft nach Zeitplan: in Ordnung, solange der Zeitplan aktiv ist
                t = unit_state(s["timer"], s["user"])
                ok = t == "active" and state != "failed"
                state = "wartet auf nächsten Lauf" if ok else (state if state == "failed" else f"Zeitplan {t}")
            res.append({"name": s["unit"][:-8], "kind": "user" if s["user"] else "systemd", "ok": ok, "state": state,
                        "desc": unit_description(s["unit"], s["user"]), "new": s["new"], "timer": bool(s["timer"]),
                        "own": True})
    if docker and shutil.which("docker"):
        out = run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}\t{{.Status}}"])
        for line in (out or "").strip().splitlines():
            p = line.split("\t")
            if len(p) == 3:
                res.append({"name": p[0], "kind": "docker", "ok": p[1] == "running", "state": p[2]})
    return res


# ---------------------------------------------------------------- Sammler

class Collector:
    def __init__(self, cfg):
        self.cfg = cfg
        self.rapl = Rapl()
        self.lock = threading.Lock()
        self.snapshot = {}
        self.db = sqlite3.connect(cfg["db"], check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS samples (ts INTEGER PRIMARY KEY, cpu REAL, mem REAL,
                power REAL, gpu REAL, vram REAL, temp REAL);
            CREATE TABLE IF NOT EXISTS energy (day TEXT PRIMARY KEY, wh REAL);
        """)
        self.db.commit()
        self.started = time.time()
        self.last_net = self.last_io = None
        psutil.cpu_percent(interval=None)
        self.services = []
        self.services_at = 0
        self.minmax = {}
        self.minmax_since = time.time()
        self.procs = ProcWatcher()
        self.net = network_info()

    def db_query(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def add_energy(self, watts, seconds):
        day = datetime.now().strftime("%Y-%m-%d")
        wh = watts * seconds / 3600
        with self.lock:
            self.db.execute("INSERT INTO energy(day, wh) VALUES(?, ?) ON CONFLICT(day) DO UPDATE SET wh = wh + ?",
                            (day, wh, wh))
            self.db.commit()

    def collect(self, dt):
        now = time.time()
        cfg = self.cfg

        cpu = psutil.cpu_percent(interval=None)
        per_core = psutil.cpu_percent(interval=None, percpu=True)
        freq = psutil.cpu_freq()
        load = os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0)
        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()

        temps = {}
        try:
            for chip, entries in (psutil.sensors_temperatures() or {}).items():
                for i, e in enumerate(entries):
                    if e.current:
                        name = TEMP_CHIPS.get(chip, chip)
                        label = e.label or (f"Sensor {i + 1}" if len(entries) > 1 else "")
                        temps[f"{name} {label}".strip()] = round(e.current, 1)
        except (AttributeError, OSError):
            pass
        cpu_temp = None
        for key in temps:
            if key.split()[0] in ("CPU", "cpu_thermal"):
                cpu_temp = max(cpu_temp or 0, temps[key])

        disks = []
        seen = set()
        for p in psutil.disk_partitions(all=False):
            if p.device in seen or p.fstype in ("squashfs", "overlay", "tmpfs") or "/snap/" in p.mountpoint:
                continue
            seen.add(p.device)
            try:
                u = psutil.disk_usage(p.mountpoint)
            except OSError:
                continue
            disks.append({"mount": p.mountpoint, "device": p.device, "fs": p.fstype,
                          "used": u.used, "total": u.total, "percent": u.percent})

        net = psutil.net_io_counters()
        io = psutil.disk_io_counters()
        rates = {"net_up": None, "net_down": None, "disk_read": None, "disk_write": None}
        if self.last_net and dt > 0:
            rates["net_up"] = (net.bytes_sent - self.last_net.bytes_sent) / dt
            rates["net_down"] = (net.bytes_recv - self.last_net.bytes_recv) / dt
        if io and self.last_io and dt > 0:
            rates["disk_read"] = (io.read_bytes - self.last_io.read_bytes) / dt
            rates["disk_write"] = (io.write_bytes - self.last_io.write_bytes) / dt
        self.last_net, self.last_io = net, io

        nv = gpus_nvidia()
        gpus = nv + gpus_sysfs(skip_nvidia=bool(nv))

        cpu_w = self.rapl.watts()
        gpu_ws = [g["power"] for g in gpus if g.get("power") is not None]
        gpu_w = round(sum(gpu_ws), 1) if gpu_ws else None
        plug_w = smart_plug_watts(cfg.get("smart_plug"))

        # Zusammensetzung des Verbrauchs: gemessen, wo möglich, sonst geschätzt
        parts = []
        if cpu_w is not None:
            parts.append({"name": "Prozessor", "watts": cpu_w, "measured": True})
        for g in gpus:
            if g.get("power") is not None:
                parts.append({"name": "Grafikkarte", "watts": g["power"], "measured": True})
            elif g["vendor"] != "Intel":  # Prozessorgrafik steckt schon im CPU-Wert
                gw = cfg.get("gpu_watts") or {"idle": 20, "max": 150}
                w = gw["idle"] + (gw["max"] - gw["idle"]) * (g.get("util") or 0) / 100
                parts.append({"name": "Grafikkarte", "watts": round(w, 1), "measured": False})
        base_w = cfg.get("idle_watts")
        if not base_w:  # nicht gesetzt (oder 0 aus älteren Configs): automatisch
            base_w = 8 if has_battery() else 30
        parts.append({"name": "Mainboard, RAM, SSD, Lüfter", "watts": base_w, "measured": False})
        dc = sum(x["watts"] for x in parts)
        eff = min(max(cfg.get("psu_efficiency") or 0.85, 0.5), 1)
        parts.append({"name": "Verluste im Netzteil", "watts": round(dc / eff - dc, 1), "measured": False})

        if plug_w is not None:
            total_w, source, estimated = plug_w, "gemessen an der Steckdose", False
        else:
            total_w = round(sum(x["watts"] for x in parts), 1)
            source, estimated = ("geschätzt, nur Prozessor gemessen" if cpu_w is not None else "geschätzt"), True

        if total_w is not None and 0 < dt < max(cfg["live_interval"], 1) * 10:
            self.add_energy(total_w, dt)

        if FANCTL:
            FANCTL.check(cpu_temp, gpus)

        if now - self.services_at > 30:
            self.services = services_status(cfg.get("services") or [], cfg.get("docker"), cfg.get("services_auto", True))
            self.services_at = now

        gpu0 = gpus[0] if gpus else {}
        vram = (100 * gpu0["mem_used"] / gpu0["mem_total"]) if gpu0.get("mem_total") else None
        if now - getattr(self, "stored_at", 0) >= cfg["interval"] - 0.2:  # Verlauf nur alle paar Sekunden speichern
            self.stored_at = now
            with self.lock:
                self.db.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?)",
                                (int(now), cpu, vm.percent, total_w, gpu0.get("util"), vram, cpu_temp))
                self.db.commit()

        snap = {
            "time": now,
            "host": {
                "name": socket.gethostname(),
                "os": f"{platform.system()} {platform.release()}",
                "distro": read_os_name(),
                "boot": psutil.boot_time(),
                "uptime": now - psutil.boot_time(),
                "monitor_since": self.started,
                "net": self.net,
                "power_control": bool(cfg.get("token")),
            },
            "cpu": {
                "percent": cpu, "cores": per_core,
                "physical": psutil.cpu_count(logical=False), "logical": psutil.cpu_count(),
                "freq": round(freq.current) if freq else None,
                "load": [round(x, 2) for x in load], "temp": cpu_temp,
                "model": cpu_model(),
            },
            "memory": {"used": vm.total - vm.available, "total": vm.total, "percent": vm.percent,
                       "cached": getattr(vm, "cached", 0),
                       "swap_used": sw.used, "swap_total": sw.total, "swap_percent": sw.percent},
            "disks": disks,
            "io": rates,
            "gpus": gpus,
            "power": {"watts": total_w, "cpu": cpu_w, "gpu": gpu_w, "plug": plug_w, "source": source,
                      "estimated": estimated, "parts": parts,
                      "today_wh": self.energy_today(), "price": cfg.get("price_per_kwh") or 0},
            "temps": temps,
            "sensors": build_sensors(cfg, cpu, freq, cpu_w, gpus, self.minmax),
            "minmax_since": self.minmax_since,
            "fan_control": FANCTL.status() if FANCTL else {"enabled": False, "channels": []},
            "fans": fans(names=cfg.get("fan_names")) + [{"group": "Grafikkarte", "chip": "nvidia", "name": g["name"], "rpm": None, "pct": g["fan"]}
                              for g in gpus if g["vendor"] == "NVIDIA" and g.get("fan") is not None],
            "services": self.services,
            "procs": self.procs.top(),
        }
        with self.lock:
            self.snapshot = snap

    def energy_today(self):
        day = datetime.now().strftime("%Y-%m-%d")
        rows = self.db_query("SELECT wh FROM energy WHERE day = ?", (day,))
        return round(rows[0][0], 1) if rows else 0.0

    def prune(self):
        cutoff = int(time.time() - self.cfg["keep_days"] * 86400)
        with self.lock:
            self.db.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
            self.db.commit()

    def loop(self):
        last = time.monotonic()
        n = 0
        while True:
            now = time.monotonic()
            try:
                self.collect(now - last)
            except Exception as e:  # Monitor soll nie wegen eines Sensors abstürzen
                print("Fehler beim Messen:", e, file=sys.stderr)
            last = now
            n += 1
            if n % 3600 == 0:
                self.prune()
            time.sleep(max(0.2, self.cfg["live_interval"] - (time.monotonic() - now)))

    def history(self, hours):
        since = int(time.time() - hours * 3600)
        # auf höchstens ~300 Punkte zusammenfassen
        bucket = max(self.cfg["interval"], int(hours * 3600 / 300))
        rows = self.db_query(
            "SELECT (ts / ?) * ?, AVG(cpu), AVG(mem), AVG(power), AVG(gpu), AVG(vram), AVG(temp) "
            "FROM samples WHERE ts >= ? GROUP BY ts / ? ORDER BY 1", (bucket, bucket, since, bucket))
        keys = ["t", "cpu", "mem", "power", "gpu", "vram", "temp"]
        return {"bucket": bucket, "points": [
            {k: (round(v, 1) if isinstance(v, float) else v) for k, v in zip(keys, r)} for r in rows]}

    def energy_days(self, days):
        since = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        rows = self.db_query("SELECT day, wh FROM energy WHERE day >= ? ORDER BY day", (since,))
        return [{"day": d, "wh": round(w, 1)} for d, w in rows]


_os_name = None


def read_os_name():
    global _os_name
    if _os_name is None:
        _os_name = ""
        for line in (read_file("/etc/os-release") or "").splitlines():
            if line.startswith("PRETTY_NAME="):
                _os_name = line.split("=", 1)[1].strip('"')
    return _os_name


_cpu_model = None


def cpu_model():
    global _cpu_model
    if _cpu_model is None:
        _cpu_model = platform.processor() or ""
        for line in (read_file("/proc/cpuinfo") or "").splitlines():
            if line.startswith("model name"):
                _cpu_model = line.split(":", 1)[1].strip()
                break
    return _cpu_model


# ---------------------------------------------------------------- Update

VERSION_FILE = os.path.join(BASE, "VERSION")
UPDATE_FILES = ["monitor.py", "install.sh", "server-monitor.service", "config.example.json", "README.md"]


def gh_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "server-monitor", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def release_notes(message):
    """Änderungsliste aus der Beschreibung auf GitHub: Zeilen mit "- " als Stichpunkte,
    sonst die Überschrift (ohne das Präfix "Server-Monitor:")."""
    lines = message.splitlines()
    bullets = [l.strip()[2:].strip() for l in lines[1:] if l.strip().startswith(("- ", "* "))]
    if bullets:
        return bullets
    subject = lines[0].split(":", 1)[1].strip() if lines[0].startswith("Server-Monitor:") else lines[0]
    return [subject[:1].upper() + subject[1:]]


def version_label(major, n):
    """n-te Änderung im Monat: 0 -> "1.0", 1 -> "1.01", 9 -> "1.09", 10 -> "1.1", 11 -> "1.11"."""
    if n == 0:
        return f"{major}.0"
    if n % 10 == 0:
        return f"{major}.{n // 10}"
    return f"{major}.{n:02d}"


def assign_versions(hist):
    """Versionsnummer je Änderung: Hauptnummer = Monat seit der allerersten Version (1, 2, 3 …),
    dahinter jede Änderung in diesem Monat (1.0, 1.01 … 1.09, 1.1, 1.11 …). hist: neueste zuerst."""
    first = None
    count = {}
    for h in reversed(hist):
        d = datetime.fromisoformat(h["date"].replace("Z", "+00:00")).astimezone()
        if first is None:
            first = (d.year, d.month)
        major = (d.year - first[0]) * 12 + (d.month - first[1]) + 1
        n = count.get(major, 0)
        count[major] = n + 1
        h["version"] = version_label(major, n)


class Updater:
    """Holt die neueste Version des Ordners aus GitHub und startet den Monitor neu.
    config.json, monitor.db und VERSION bleiben unberührt."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.cache = (0, None)

    def current(self):
        return (read_file(VERSION_FILE) or "").split("\n")[0] or None

    def history(self, force=False):
        """Alle Änderungen am Monitor-Ordner, neueste zuerst, jeweils mit Versionsnummer."""
        t, data = self.cache
        if data and not force and time.time() - t < 600:  # GitHub erlaubt ohne Anmeldung 60 Anfragen/Std
            return data
        c = self.cfg
        commits = []
        for page in range(1, 11):
            url = (f"https://api.github.com/repos/{c['update_repo']}/commits"
                   f"?sha={urllib.request.quote(c['update_branch'], safe='')}&path={c['update_path']}"
                   f"&per_page=100&page={page}")
            batch = gh_json(url)
            commits += batch
            if len(batch) < 100:
                break
        if not commits:
            raise RuntimeError("Keine Version auf GitHub gefunden")
        data = [{"sha": x["sha"], "message": x["commit"]["message"].split("\n")[0],
                 "notes": release_notes(x["commit"]["message"]),
                 "date": x["commit"]["committer"]["date"]} for x in commits]
        assign_versions(data)
        self.cache = (time.time(), data)
        return data

    def latest(self, force=False):
        return self.history(force)[0]

    def status(self, force=False):
        cur = self.current()
        try:
            hist = self.history(force)
        except Exception as e:
            return {"current": cur, "error": f"GitHub nicht erreichbar: {e}"}
        lat = hist[0]
        installed = next((h for h in hist if h["sha"] == cur), None)
        # alle Versionen, die neuer sind als die installierte (für "Neu im Update")
        newer = []
        for h in hist:
            if h["sha"] == cur:
                break
            newer.append(h)
        if installed is None:
            newer = newer[:1]
        return {"current": cur, "installed": installed, "latest": lat, "newer": newer[:15],
                "available": cur != lat["sha"]}

    def install(self):
        if not self.lock.acquire(blocking=False):
            raise RuntimeError("Update läuft bereits")
        try:
            lat = self.latest(force=True)
            url = f"https://codeload.github.com/{self.cfg['update_repo']}/tar.gz/{lat['sha']}"
            tmp = tempfile.mkdtemp(prefix=".update-", dir=BASE)
            try:
                archive = os.path.join(tmp, "src.tar.gz")
                req = urllib.request.Request(url, headers={"User-Agent": "server-monitor"})
                with urllib.request.urlopen(req, timeout=60) as r, open(archive, "wb") as f:
                    shutil.copyfileobj(r, f)
                with tarfile.open(archive) as tar:
                    top = tar.getnames()[0].split("/")[0]
                    prefix = f"{top}/{self.cfg['update_path'].strip('/')}/"
                    members = [m for m in tar.getmembers() if m.name.startswith(prefix)]
                    tar.extractall(tmp, members=members, filter="data")
                src = os.path.join(tmp, prefix)
                new_main = os.path.join(src, "monitor.py")
                with open(new_main, encoding="utf-8") as f:
                    compile(f.read(), new_main, "exec")  # kaputte Version gar nicht erst einspielen
                if not os.path.isfile(os.path.join(src, "web", "index.html")):
                    raise RuntimeError("Download unvollständig (web/index.html fehlt)")
                for name in UPDATE_FILES:
                    p = os.path.join(src, name)
                    if os.path.isfile(p):
                        shutil.copy2(p, os.path.join(BASE, name + ".new"))
                        os.replace(os.path.join(BASE, name + ".new"), os.path.join(BASE, name))
                old = os.path.join(tmp, "web-alt")
                if os.path.isdir(WEB):
                    os.rename(WEB, old)
                shutil.copytree(os.path.join(src, "web"), WEB)
                with open(VERSION_FILE, "w") as f:
                    f.write(f"{lat['sha']}\n{lat['message']}\n{lat['date']}\n{lat.get('version', '')}\n")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            return lat
        finally:
            self.lock.release()


def network_info():
    """Netzwerkkarte der Standardroute: Name, MAC-Adresse, IP und Wake-on-LAN-Status."""
    iface = None
    for line in (read_file("/proc/net/route") or "").splitlines()[1:]:
        p = line.split()
        if len(p) > 2 and p[1] == "00000000":
            iface = p[0]
            break
    if not iface:
        return {}
    mac = read_file(f"/sys/class/net/{iface}/address")
    ip = None
    for a in psutil.net_if_addrs().get(iface, []):
        if a.family == socket.AF_INET:
            ip = a.address
    wol = None
    if shutil.which("ethtool"):
        for line in (run(["ethtool", iface]) or "").splitlines():
            line = line.strip()
            if line.startswith("Wake-on:"):
                wol = "g" in line.split(":", 1)[1]
    return {"iface": iface, "mac": mac, "ip": ip, "wol": wol}


def power_action(action):
    """Neu starten oder herunterfahren, kurz nachdem die Antwort an die App raus ist."""
    def go():
        time.sleep(1.5)
        if FANCTL:
            FANCTL.restore_all("PC wird " + ("neu gestartet" if action == "reboot" else "heruntergefahren"))
        subprocess.Popen(["systemctl", action])
    threading.Thread(target=go, daemon=True).start()


def restart_soon():
    """Startet das Programm mit der neuen monitor.py neu (gleicher Prozess, gleicher Port)."""
    def go():
        time.sleep(1)
        if FANCTL:
            FANCTL.restore_all("Neustart")
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable] + sys.argv)
    threading.Thread(target=go, daemon=True).start()


# ---------------------------------------------------------------- HTTP

def make_handler(collector, cfg, updater):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=WEB, **kw)

        def log_message(self, *a):
            pass

        def send_json(self, data, code=200):
            body = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            token = cfg.get("token")
            if not token:
                return True
            given = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            if given == token:
                return True
            self.send_json({"error": "Zugriffsschlüssel fehlt oder falsch"}, 401)
            return False

        def do_POST(self):
            u = urlparse(self.path)
            if u.path not in ("/api/update", "/api/minmax-reset", "/api/fan", "/api/power"):
                return self.send_json({"error": "nicht gefunden"}, 404)
            if not self.authorized():
                return
            if u.path == "/api/power":
                if self.headers.get("X-Monitor-Update") != "1":
                    return self.send_json({"error": "Header fehlt"}, 400)
                if not cfg.get("token"):  # ohne Zugangsschlüssel könnte jeder im Netz den PC ausschalten
                    return self.send_json({"error": "Erst einen Zugangsschlüssel (token) in der config.json setzen"}, 403)
                try:
                    length = min(int(self.headers.get("Content-Length") or 0), 1000)
                    action = json.loads(self.rfile.read(length) or b"{}").get("action")
                except ValueError:
                    action = None
                if action not in ("reboot", "poweroff"):
                    return self.send_json({"error": "Unbekannte Aktion"}, 400)
                self.send_json({"ok": True, "action": action})
                return power_action(action)
            if u.path == "/api/fan":
                if self.headers.get("X-Monitor-Update") != "1":
                    return self.send_json({"error": "Header fehlt"}, 400)
                if not cfg.get("fan_control"):
                    return self.send_json({"error": "Lüftersteuerung ist in der config.json ausgeschaltet"}, 403)
                try:
                    length = min(int(self.headers.get("Content-Length") or 0), 10000)
                    data = json.loads(self.rfile.read(length) or b"{}")
                    FANCTL.set(str(data.get("id")), data.get("mode"), data.get("pct"))
                except (ValueError, TypeError) as e:
                    return self.send_json({"error": str(e)}, 400)
                except OSError as e:
                    return self.send_json({"error": f"Lüfter lässt sich nicht steuern: {e}"}, 500)
                return self.send_json({"ok": True})
            if u.path == "/api/minmax-reset":
                if self.headers.get("X-Monitor-Update") != "1":
                    return self.send_json({"error": "Header fehlt"}, 400)
                collector.minmax.clear()
                collector.minmax_since = time.time()
                return self.send_json({"ok": True})
            # Eigener Header: fremde Webseiten können so keinen Update-Klick auslösen
            if self.headers.get("X-Monitor-Update") != "1":
                return self.send_json({"error": "Header fehlt"}, 400)
            result = {"ok": True, "updated": False}
            try:
                st = updater.status(force=True)
                if st.get("error"):
                    result["warning"] = st["error"]
                elif st.get("available"):
                    result["installed"] = updater.install()
                    result["updated"] = True
            except Exception as e:  # trotzdem neu starten, nur ohne neue Version
                result["warning"] = f"Update fehlgeschlagen: {e}"
            self.send_json(result)
            restart_soon()

        def end_headers(self):
            if not self.path.startswith("/api/"):
                self.send_header("Cache-Control", "no-cache")
            super().end_headers()

        def send_index(self):
            path = os.path.join(WEB, "index.html")
            with open(path, encoding="utf-8") as f:
                html = f.read()
            v = int(max(os.path.getmtime(os.path.join(WEB, n)) for n in ("index.html", "app.js", "style.css")))
            html = html.replace('src="app.js"', f'src="app.js?v={v}"').replace('href="style.css"', f'href="style.css?v={v}"')
            body = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                return self.send_index()
            if not u.path.startswith("/api/"):
                return super().do_GET()
            q = parse_qs(u.query)
            if not self.authorized():
                return
            try:
                if u.path == "/api/update":
                    return self.send_json(updater.status(force="force" in q))
                if u.path == "/api/status":
                    with collector.lock:
                        snap = collector.snapshot
                    return self.send_json(snap or {"starting": True})
                if u.path == "/api/history":
                    hours = min(max(float(q.get("hours", ["24"])[0]), 0.1), cfg["keep_days"] * 24)
                    return self.send_json(collector.history(hours))
                if u.path == "/api/energy":
                    days = min(max(int(q.get("days", ["14"])[0]), 1), 366)
                    return self.send_json(collector.energy_days(days))
            except ValueError:
                return self.send_json({"error": "ungültiger Parameter"}, 400)
            self.send_json({"error": "nicht gefunden"}, 404)

    return Handler


def main():
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(BASE, "config.json")
    cfg = load_config(cfg_path)
    global FANCTL
    SERVICE_NAMES.update(cfg.get("service_names") or {})
    FANCTL = FanControl(cfg)

    def stop(signum, frame):  # systemctl stop / Herunterfahren: Lüfter zurück auf Automatik
        FANCTL.restore_all("Monitor beendet")
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    collector = Collector(cfg)
    threading.Thread(target=collector.loop, daemon=True).start()
    server = ThreadingHTTPServer((cfg["bind"], cfg["port"]), make_handler(collector, cfg, Updater(cfg)))
    print(f"Server-Monitor läuft auf http://{cfg['bind']}:{cfg['port']}  (Config: {cfg_path})")
    if not collector.rapl.zones:
        print("Hinweis: keine RAPL-Werte lesbar (CPU-Strom). Als root starten oder Steckdose konfigurieren.")
    server.serve_forever()


if __name__ == "__main__":
    main()
