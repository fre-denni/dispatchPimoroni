#!/usr/bin/env python3
"""DispatchPi - configurazione del Wi-Fi senza computer.

Se la cornice resta offline per qualche minuto:
  1. ferma dispatch.service e crea una sua rete Wi-Fi (hotspot);
  2. mostra sullo schermo un QR code con le istruzioni;
  3. dal telefono si sceglie la rete di casa e si inserisce la password;
  4. se la connessione riesce torna l'ultima foto e riparte dispatch.service.

Gira come root (serve per NetworkManager e per la porta 80).

Uso:
  sudo python wifi_setup.py                       # servizio
  python wifi_setup.py --preview setup.png        # anteprima della schermata
  python wifi_setup.py --demo-portal 8080         # pagina web di prova, senza toccare la rete
"""
import argparse
import html
import logging
import os
import re
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
os.environ["HOME"] = str(BASE.parent)  # "~" nel config = home dell'utente, anche da root

import dispatch as d  # noqa: E402  (stesso stile dei messaggi e stesso schermo)
from PIL import Image  # noqa: E402

IFACE = "wlan0"
AP_IP = "10.42.0.1"  # indirizzo standard degli hotspot di NetworkManager
HOTSPOT_CON = "dispatch-setup"
log = logging.getLogger("wifi-setup")


# --------------------------------------------------------------------------
# NetworkManager
# --------------------------------------------------------------------------
def nmcli(*args, timeout=60, check=True):
    r = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return r.stdout


def _split(line):
    """Divide una riga di `nmcli -t` rispettando i ':' scritti come '\\:'."""
    return [p.replace("\\:", ":") for p in re.split(r"(?<!\\):", line)]


def online():
    for line in nmcli("-t", "-f", "DEVICE,STATE,CONNECTION", "device", check=False).splitlines():
        dev, state, con = (_split(line) + ["", "", ""])[:3]
        if dev == IFACE and state == "connected" and con != HOTSPOT_CON:
            return True
    return False


def wait_online(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if online():
            return True
        time.sleep(3)
    return False


def scan():
    """Reti visibili, dalla più forte. Va fatto PRIMA di accendere l'hotspot."""
    nmcli("device", "wifi", "rescan", "ifname", IFACE, check=False)
    time.sleep(5)
    out = nmcli("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                "ifname", IFACE, check=False)
    nets = {}
    for line in out.splitlines():
        ssid, signal, security = (_split(line) + ["", "0", ""])[:3]
        if not ssid:
            continue
        signal = int(signal or 0)
        if ssid not in nets or signal > nets[ssid][0]:
            nets[ssid] = (signal, security)
    return sorted(nets.items(), key=lambda n: -n[1][0])


def has_clients():
    try:
        out = subprocess.run(["iw", "dev", IFACE, "station", "dump"],
                             capture_output=True, text=True, timeout=10).stdout
        return "Station" in out
    except (OSError, subprocess.SubprocessError):
        return False


def start_hotspot(ssid, password):
    """Hotspot con impostazioni esplicite: il chip Wi-Fi del Pi Zero W funziona
    da access point in modo affidabile solo con WPA2/AES e PMF disattivata."""
    nmcli("connection", "delete", HOTSPOT_CON, check=False)
    nmcli("connection", "add", "type", "wifi", "ifname", IFACE, "con-name", HOTSPOT_CON,
          "autoconnect", "no", "ssid", ssid,
          "802-11-wireless.mode", "ap",
          "802-11-wireless.band", "bg",
          "802-11-wireless.channel", "6",
          "ipv4.method", "shared",
          "ipv4.addresses", f"{AP_IP}/24",
          "ipv6.method", "disabled",
          "wifi-sec.key-mgmt", "wpa-psk",
          "wifi-sec.psk", password,
          "wifi-sec.proto", "rsn",
          "wifi-sec.pairwise", "ccmp",
          "wifi-sec.group", "ccmp",
          "wifi-sec.pmf", "disable")
    nmcli("connection", "up", HOTSPOT_CON, timeout=60)
    log.info("Hotspot %s attivo", ssid)


def stop_hotspot():
    nmcli("connection", "down", HOTSPOT_CON, check=False)
    nmcli("connection", "delete", HOTSPOT_CON, check=False)


def delete_profiles_for(ssid):
    """Elimina i profili salvati per questa rete (es. con una password vecchia)."""
    out = nmcli("-t", "-f", "NAME,TYPE", "connection", "show", check=False)
    for line in out.splitlines():
        name, ctype = (_split(line) + ["", ""])[:2]
        if ctype == "802-11-wireless" and name != HOTSPOT_CON:
            saved = nmcli("-g", "802-11-wireless.ssid", "connection", "show", name,
                          check=False).strip()
            if saved == ssid:
                nmcli("connection", "delete", name, check=False)


def try_connect(ssid, password):
    stop_hotspot()
    time.sleep(3)
    delete_profiles_for(ssid)
    nmcli("device", "wifi", "rescan", "ifname", IFACE, check=False)
    time.sleep(5)
    args = ["device", "wifi", "connect", ssid, "ifname", IFACE]
    if password:
        args += ["password", password]
    try:
        nmcli(*args, timeout=90)
    except (RuntimeError, subprocess.SubprocessError) as exc:
        log.warning("Connessione a %s fallita: %s", ssid, exc)
        delete_profiles_for(ssid)
        return False
    if wait_online(30):
        log.info("Collegato a %s", ssid)
        return True
    delete_profiles_for(ssid)
    return False


def service(action):
    subprocess.run(["systemctl", action, "dispatch"], check=False)


# --------------------------------------------------------------------------
# Schermo
# --------------------------------------------------------------------------
def _wifi_qr_payload(ssid, password):
    esc = lambda s: re.sub(r'([\\;,:"])', r"\\\1", s)  # noqa: E731
    return f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(password)};;"


def setup_screen(cfg, error=None):
    import qrcode

    w = cfg["wifi_setup"]
    W, H = d.canvas_size(cfg)
    img = Image.new("RGB", (W, H), "white")

    qr = qrcode.QRCode(border=0, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(_wifi_qr_payload(w["hotspot_ssid"], w["hotspot_password"]))
    qr.make(fit=True)
    q = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    side = min(W, H) // 2
    side -= side % q.size[0] if q.size[0] <= side else 0  # moduli interi: QR nitido
    q = q.resize((side, side), Image.NEAREST)
    top = cfg["caption"]["margin"] * 3
    img.paste(q, ((W - side) // 2, top))

    text = (f"{error}\n" if error else "") + (
        "La cornice non è collegata a Internet.\n"
        f"Inquadra il codice con il telefono, oppure collegati alla rete "
        f"«{w['hotspot_ssid']}» (password: {w['hotspot_password']}).\n"
        f"Si aprirà una pagina per scegliere il Wi-Fi di casa. "
        f"Se non si apre, vai su http://{AP_IP}"
    )
    return d.draw_box(img, text, cfg, top + side + cfg["caption"]["margin"] * 2, max_lines=14)


class Screen:
    """Aggiorna l'e-ink solo se il contenuto cambia (ogni refresh dura ~15-30 s)."""

    def __init__(self, cfg):
        self.cfg, self.current, self.display = cfg, None, None

    def _show(self, key, make):
        if key == self.current:
            return
        if self.display is None:
            self.display = d.Display(self.cfg)
        self.display.show(make(), remember=False)
        self.current = key

    def setup(self, error=None):
        self._show(("setup", error), lambda: setup_screen(self.cfg, error))

    def message(self, text):
        self._show(("msg", text), lambda: d.message_screen(text, self.cfg))

    def last_photo(self):
        path = self.cfg["storage"]["path"] / "ultima.png"
        if path.exists():
            self._show(("foto",), lambda: Image.open(path).convert("RGB"))
        self.current = None


# --------------------------------------------------------------------------
# Pagina web (captive portal)
# --------------------------------------------------------------------------
PAGE = """<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Wi-Fi della cornice</title><style>
body{{font-family:Georgia,serif;max-width:26rem;margin:2rem auto;padding:0 1.2rem;color:#111}}
h1{{font-style:italic;font-size:1.4rem}} label{{display:block;margin:1.1rem 0 .3rem;font-weight:bold}}
select,input,button{{width:100%;box-sizing:border-box;font-size:1.05rem;padding:.7rem;
border:2px solid #111;border-radius:0;background:#fff}} button{{margin-top:1.5rem;
background:#111;color:#fff;font-weight:bold}} .err{{border:2px solid #111;padding:.7rem;font-style:italic}}
small{{color:#555}}</style></head><body>
<h1>Collega la cornice al Wi-Fi</h1>{error}
<form method="post" action="/">
<label for="ssid">Rete</label><select id="ssid" name="ssid">{options}</select>
<label for="manuale">…oppure scrivi il nome della rete</label>
<input id="manuale" name="manuale" autocomplete="off" autocapitalize="none">
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="off">
<button type="submit">Collega</button></form>
<p><small>Dopo aver premuto «Collega» il telefono perderà questa rete: è normale.
Guarda lo schermo della cornice.</small></p></body></html>"""

DONE = """<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Fatto</title>
<style>body{{font-family:Georgia,serif;max-width:26rem;margin:2rem auto;padding:0 1.2rem}}</style>
</head><body><h1><i>Mi sto collegando a «{ssid}»…</i></h1>
<p>Fra poco il telefono si scollegherà dalla cornice. Se la connessione riesce,
sulla cornice tornerà l'ultima foto; altrimenti ricomparirà il codice da inquadrare.</p>
</body></html>"""


class Portal:
    def __init__(self, networks, error=None, port=80):
        self.networks, self.error, self.port = networks, error, port
        self.choice = None
        self.submitted = threading.Event()
        self.server = None

    def _handler(self):
        portal = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, body, code=200):
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                host = (self.headers.get("Host") or "").split(":")[0]
                if host not in (AP_IP, "localhost", "127.0.0.1") and portal.port == 80:
                    # qualsiasi altro indirizzo -> pagina della cornice (fa aprire il portale)
                    self.send_response(302)
                    self.send_header("Location", f"http://{AP_IP}/")
                    self.end_headers()
                    return
                options = "".join(
                    f'<option value="{html.escape(s, True)}">{html.escape(s)}'
                    f'{"" if sec else " (aperta)"} · {sig}%</option>'
                    for s, (sig, sec) in portal.networks
                ) or '<option value="">Nessuna rete trovata: scrivi il nome qui sotto</option>'
                error = f'<p class="err">{html.escape(portal.error)}</p>' if portal.error else ""
                self._send(PAGE.format(options=options, error=error))

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                form = urllib.parse.parse_qs(self.rfile.read(length).decode(), keep_blank_values=True)
                ssid = (form.get("manuale", [""])[0].strip() or form.get("ssid", [""])[0])
                if not ssid:
                    return self.do_GET()
                portal.choice = (ssid, form.get("password", [""])[0])
                self._send(DONE.format(ssid=html.escape(ssid)))
                portal.submitted.set()

        return Handler

    def start(self):
        self.server = ThreadingHTTPServer(("0.0.0.0", self.port), self._handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


# --------------------------------------------------------------------------
# Servizio
# --------------------------------------------------------------------------
def setup_mode(cfg, screen, error=None):
    """Un giro di configurazione. True se alla fine la cornice è online."""
    w = cfg["wifi_setup"]
    service("stop")
    networks = scan()
    log.info("Reti visibili: %s", ", ".join(n for n, _ in networks) or "nessuna")
    start_hotspot(w["hotspot_ssid"], w["hotspot_password"])
    portal = Portal(networks, error)
    portal.start()
    screen.setup(error)

    deadline = time.monotonic() + w["retry_minutes"] * 60
    while not portal.submitted.wait(10):
        if has_clients():  # qualcuno sta compilando: aspettiamo
            deadline = max(deadline, time.monotonic() + 5 * 60)
        if time.monotonic() > deadline:
            break
    time.sleep(2)  # lascia arrivare la pagina di conferma al telefono
    portal.stop()

    if portal.choice:
        ssid, password = portal.choice
        screen.message(f"Mi sto collegando a «{ssid}»…")
        if try_connect(ssid, password):
            return True
        return f"Non sono riuscita a collegarmi a «{ssid}». Controlla la password e riprova."

    # nessuno ha configurato nulla: proviamo da soli le reti già note
    stop_hotspot()
    return True if wait_online(90) else error


def run(cfg):
    w = cfg["wifi_setup"]
    screen = Screen(cfg)
    offline_since, error = None, None
    stop_hotspot()  # se il Pi si era spento in modalità configurazione
    while True:
        if online():
            offline_since = None
            time.sleep(30)
            continue
        offline_since = offline_since or time.monotonic()
        if time.monotonic() - offline_since < w["after_minutes"] * 60:
            time.sleep(15)
            continue
        log.info("Offline da %d minuti: avvio la configurazione Wi-Fi", w["after_minutes"])
        while True:
            result = setup_mode(cfg, screen, error)
            if result is True:
                break
            error = result
        error, offline_since = None, None
        screen.last_photo()
        service("start")


def main():
    ap = argparse.ArgumentParser(description="DispatchPi - configurazione Wi-Fi")
    ap.add_argument("--config", default=BASE / "config.toml")
    ap.add_argument("--preview", metavar="PNG", help="salva un'anteprima della schermata")
    ap.add_argument("--error", help="testo di errore da mostrare nell'anteprima")
    ap.add_argument("--demo-portal", type=int, metavar="PORTA",
                    help="avvia solo la pagina web, con reti finte, senza toccare la rete")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = d.load_config(args.config)

    if args.preview:
        setup_screen(cfg, args.error).save(args.preview)
        log.info("Anteprima salvata in %s", args.preview)
    elif args.demo_portal:
        fake = [("Casa Rossi", (82, "WPA2")), ("Vodafone-1234", (55, "WPA2")), ("Ospiti", (30, ""))]
        portal = Portal(fake, args.error, port=args.demo_portal)
        portal.start()
        log.info("Pagina di prova su http://localhost:%d", args.demo_portal)
        portal.submitted.wait()
        log.info("Scelta: rete %r, password di %d caratteri",
                 portal.choice[0], len(portal.choice[1]))
        time.sleep(1)
        portal.stop()
    else:
        run(cfg)


if __name__ == "__main__":
    main()
