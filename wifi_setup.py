#!/usr/bin/env python3
"""DispatchPi - configurazione del Wi-Fi senza computer.

Quando la cornice non riesce a raggiungere la casella email:
  * se non è collegata a nessuna rete, dopo `after_minutes`;
  * se è collegata ma senza Internet, prima prova le altre reti note e poi,
    dopo `no_internet_minutes`,
  1. ferma dispatch.service e crea una sua rete Wi-Fi (hotspot);
  2. mostra sullo schermo un QR code con le istruzioni;
  3. dal telefono si sceglie la rete: la pagina si adatta al tipo di rete
     (password, account con certificato, rete aperta);
  4. se la connessione funziona davvero torna l'ultima foto e riparte dispatch.

Gira come root (serve per NetworkManager e per la porta 80).

Uso:
  sudo python wifi_setup.py                       # servizio
  python wifi_setup.py --preview setup.png        # anteprima della schermata
  python wifi_setup.py --demo-portal 8080         # pagina web di prova, senza toccare la rete
"""
import argparse
import base64
import html
import logging
import os
import re
import socket
import ssl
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
CERT_DIR = Path("/etc/NetworkManager/certs")
log = logging.getLogger("wifi-setup")

DEFAULTS = {"after_minutes": 5, "no_internet_minutes": 20, "retry_minutes": 10}


def setting(cfg, key):
    return cfg.get("wifi_setup", {}).get(key, DEFAULTS.get(key))


# --------------------------------------------------------------------------
# Stato della rete
# --------------------------------------------------------------------------
def nmcli(*args, timeout=60, check=True):
    r = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return r.stdout


def _split(line):
    """Divide una riga di `nmcli -t` rispettando i ':' scritti come '\\:'."""
    return [p.replace("\\:", ":") for p in re.split(r"(?<!\\):", line)]


def active_wifi():
    """Nome della connessione Wi-Fi attiva (non l'hotspot), oppure None."""
    for line in nmcli("-t", "-f", "DEVICE,STATE,CONNECTION", "device", check=False).splitlines():
        dev, state, con = (_split(line) + ["", "", ""])[:3]
        if dev == IFACE and state == "connected" and con != HOTSPOT_CON:
            return con
    return None


def internet_ok(cfg, timeout=8):
    """La prova che conta: si riesce ad aprire una connessione al server email?"""
    try:
        with socket.create_connection((cfg["email"]["server"], 993), timeout=timeout):
            return True
    except OSError:
        return False


def state(cfg):
    """'online', 'limitata' (collegata ma senza Internet) oppure 'offline'."""
    if not active_wifi():
        return "offline"
    return "online" if internet_ok(cfg) else "limitata"


def wait_for(check, seconds, step=3):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(step)
    return False


def scan():
    """Reti visibili {ssid: (segnale, sicurezza)}, dalla più forte.
    Va fatto PRIMA di accendere l'hotspot. Il Pi Zero W vede solo i 2,4 GHz."""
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


def saved_wifi():
    """Profili Wi-Fi salvati: [(nome, ssid, priorità)], dalla priorità più alta."""
    out = nmcli("-t", "-f", "NAME,TYPE", "connection", "show", check=False)
    result = []
    for line in out.splitlines():
        name, ctype = (_split(line) + ["", ""])[:2]
        if ctype != "802-11-wireless" or name == HOTSPOT_CON:
            continue
        info = nmcli("-g", "802-11-wireless.ssid,connection.autoconnect-priority",
                     "connection", "show", name, check=False).splitlines()
        if len(info) >= 2:
            result.append((name, info[0], int(info[1] or 0)))
    return sorted(result, key=lambda c: -c[2])


def try_other_known(cfg):
    """Collegata ma senza Internet: prova le altre reti salvate e visibili."""
    current = active_wifi()
    visible = {ssid for ssid, _ in scan()}
    for name, ssid, _prio in saved_wifi():
        if name == current or ssid not in visible:
            continue
        log.info("Provo la rete nota %s", ssid)
        try:
            nmcli("connection", "up", name, timeout=60)
        except (RuntimeError, subprocess.SubprocessError):
            continue
        if wait_for(lambda: internet_ok(cfg), 30, 5):
            log.info("Internet raggiunto tramite %s", ssid)
            return True
    return False


def has_clients():
    try:
        out = subprocess.run(["iw", "dev", IFACE, "station", "dump"],
                             capture_output=True, text=True, timeout=10).stdout
        return "Station" in out
    except (OSError, subprocess.SubprocessError):
        return False


def service(action):
    subprocess.run(["systemctl", action, "dispatch"], check=False)


# --------------------------------------------------------------------------
# Hotspot e connessione
# --------------------------------------------------------------------------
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
    for name, saved_ssid, _ in saved_wifi():
        if saved_ssid == ssid:
            nmcli("connection", "delete", name, check=False)


def _slug(text):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_") or "rete"


def save_cert(ssid, pem):
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    path = CERT_DIR / f"{_slug(ssid)}.pem"
    path.write_text(pem)
    path.chmod(0o644)
    return path


def connect(choice):
    """Crea il profilo per la rete scelta e lo attiva. Non controlla Internet."""
    ssid, kind = choice["ssid"], choice["kind"]
    if kind == "eap":
        args = ["connection", "add", "type", "wifi", "ifname", IFACE, "con-name", ssid,
                "ssid", ssid, "wifi-sec.key-mgmt", "wpa-eap",
                "802-1x.eap", choice["eap"], "802-1x.phase2-auth", choice["phase2"],
                "802-1x.identity", choice["identity"], "802-1x.password", choice["password"]]
        if choice.get("anon"):
            args += ["802-1x.anonymous-identity", choice["anon"]]
        if choice["verify"] == "cert":
            args += ["802-1x.ca-cert", str(save_cert(ssid, choice["cert_pem"]))]
        elif choice["verify"] == "system":
            args += ["802-1x.system-ca-certs", "yes"]
        if choice.get("domain") and choice["verify"] != "none":
            args += ["802-1x.domain-suffix-match", choice["domain"]]
        nmcli(*args)
        nmcli("connection", "up", ssid, timeout=90)
    else:  # "psk" o "aperta": NetworkManager riconosce da solo il tipo di sicurezza
        args = ["device", "wifi", "connect", ssid, "ifname", IFACE]
        if kind == "psk":
            args += ["password", choice["password"]]
        nmcli(*args, timeout=90)
    # le reti scelte dall'utente vengono prima dell'hotspot del telefono (priorità 1)
    for name, saved_ssid, _ in saved_wifi():
        if saved_ssid == ssid:
            nmcli("connection", "modify", name, "connection.autoconnect-priority", "10",
                  check=False)


def try_connect(cfg, choice):
    """True se la cornice raggiunge Internet, altrimenti il messaggio d'errore."""
    ssid = choice["ssid"]
    stop_hotspot()
    time.sleep(3)
    delete_profiles_for(ssid)
    nmcli("device", "wifi", "rescan", "ifname", IFACE, check=False)
    time.sleep(5)
    try:
        connect(choice)
    except (RuntimeError, subprocess.SubprocessError) as exc:
        log.warning("Connessione a %s fallita: %s", ssid, exc)
        delete_profiles_for(ssid)
        if choice["kind"] == "eap":
            return (f"Non sono riuscita a collegarmi a «{ssid}». Controlla account, "
                    "password e certificato.")
        return f"Non sono riuscita a collegarmi a «{ssid}». Controlla la password."
    if wait_for(lambda: internet_ok(cfg), 45, 5):
        log.info("Collegata a %s con accesso a Internet", ssid)
        return True
    log.warning("%s: collegata ma senza Internet", ssid)
    delete_profiles_for(ssid)  # altrimenti la cornice ci tornerebbe sempre
    return (f"Collegata a «{ssid}», ma senza accesso a Internet. Forse la rete "
            "chiede di accedere da una pagina web, cosa che la cornice non può fare. "
            "Prova un'altra rete.")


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
        "La cornice non riesce a raggiungere Internet.\n"
        f"Inquadra il codice con il telefono, oppure collegati alla rete "
        f"«{w['hotspot_ssid']}» (password: {w['hotspot_password']}).\n"
        f"Si aprirà una pagina per scegliere il Wi-Fi di casa. "
        f"Se non si apre, vai su http://{AP_IP}"
    )
    return d.draw_box(img, text, cfg, top + side + cfg["caption"]["margin"] * 2, max_lines=16)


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
def network_kind(security):
    """'eap' (account aziendale/802.1X), 'psk' (password) o 'aperta'."""
    if not security or security in ("--",):
        return "aperta"
    return "eap" if "802.1X" in security.upper() else "psk"


def parse_cert(b64):
    """Certificato caricato dal telefono (PEM o DER) -> testo PEM, o ValueError."""
    raw = base64.b64decode(b64 or "", validate=False)
    if not raw:
        raise ValueError("nessun file")
    if b"-----BEGIN CERTIFICATE-----" in raw:
        pem = raw.decode("ascii", "ignore")
        blocks = re.findall(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", pem, re.S)
        for b in blocks:
            ssl.PEM_cert_to_DER_cert(b)  # controllo di validità
        if not blocks:
            raise ValueError("file non valido")
        return "\n".join(blocks) + "\n"
    pem = ssl.DER_cert_to_PEM_cert(raw)
    ssl.PEM_cert_to_DER_cert(pem)
    return pem


PAGE = """<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Wi-Fi della cornice</title><style>
body{{font-family:Georgia,serif;max-width:26rem;margin:2rem auto;padding:0 1.2rem;color:#111}}
h1{{font-style:italic;font-size:1.4rem}} label{{display:block;margin:1.1rem 0 .3rem;font-weight:bold}}
select,input,button{{width:100%;box-sizing:border-box;font-size:1.05rem;padding:.7rem;
border:2px solid #111;border-radius:0;background:#fff;color:#111}}
button{{margin-top:1.5rem;background:#111;color:#fff;font-weight:bold}}
.err,.warn{{border:2px solid #111;padding:.7rem;font-style:italic;margin:1rem 0}}
.tipo{{font-style:italic;margin:.4rem 0 0}} .row{{display:flex;gap:.6rem}} .row>div{{flex:1}}
small{{color:#555}} [hidden]{{display:none!important}}
details{{margin-top:1rem}} summary{{cursor:pointer;font-weight:bold}}</style></head><body>
<h1>Collega la cornice al Wi-Fi</h1>{error}
<form method="post" action="/" id="f">
<label for="ssid">Rete</label>
<select id="ssid" name="ssid">{options}</select>
<p class="tipo" id="tipo"></p>
<small>Non vedi la tua rete? La cornice vede solo le reti a 2,4 GHz.</small>

<details id="altra"><summary>Scrivi il nome di un'altra rete</summary>
<label for="manuale">Nome della rete</label>
<input id="manuale" name="manuale" autocomplete="off" autocapitalize="none" spellcheck="false">
</details>

<label for="kind">Tipo di accesso</label>
<select id="kind" name="kind">
<option value="psk">Password</option>
<option value="eap">Account e password (802.1X)</option>
<option value="aperta">Nessuna password (rete aperta)</option>
</select>

<div data-for="eap">
<label for="identity">Nome account</label>
<input id="identity" name="identity" autocomplete="off" autocapitalize="none" spellcheck="false">
</div>

<div data-for="psk eap">
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="off">
</div>

<div data-for="eap">
<label for="verify">Verifica del server</label>
<select id="verify" name="verify">
<option value="cert">Con un certificato che carico ora</option>
<option value="system">Con i certificati pubblici</option>
<option value="none">Non verificare (meno sicuro)</option>
</select>
<div data-verify="cert">
<label for="certfile">Certificato (.pem, .cer, .crt)</label>
<input id="certfile" type="file" accept=".pem,.cer,.crt,.der">
<input type="hidden" name="cert_b64" id="cert_b64">
</div>
<div data-verify="cert system">
<label for="domain">Nome del server <small>(facoltativo)</small></label>
<input id="domain" name="domain" autocomplete="off" autocapitalize="none" spellcheck="false"
 placeholder="es. radius.esempio.it">
</div>
<p class="warn" data-verify="none">Senza verifica, una rete falsa con lo stesso nome
potrebbe leggere account e password. Usalo solo se non hai altre possibilità.</p>
<details><summary>Impostazioni avanzate</summary>
<div class="row"><div><label for="eap">Metodo EAP</label>
<select id="eap" name="eap"><option value="peap">PEAP</option><option value="ttls">TTLS</option></select></div>
<div><label for="phase2">Fase 2</label>
<select id="phase2" name="phase2"><option value="mschapv2">MSCHAPV2</option><option value="pap">PAP</option></select></div></div>
<label for="anon">Identità anonima <small>(facoltativa)</small></label>
<input id="anon" name="anon" autocomplete="off" autocapitalize="none" spellcheck="false">
</details>
</div>

<button type="submit">Collega</button></form>
<p><small>Dopo aver premuto «Collega» il telefono perderà questa rete: è normale.
Guarda lo schermo della cornice.</small></p>
<script>
const $=id=>document.getElementById(id);
const labels={{psk:"Rete protetta da password",eap:"Rete con account (aziendale o universitaria)",
 aperta:"Rete aperta, senza password"}};
function detected(){{
  if($("manuale").value.trim()) return null;
  const o=$("ssid").selectedOptions[0]; return o?o.dataset.kind:null;
}}
function refresh(fromNetwork){{
  const k=detected();
  if(fromNetwork&&k) $("kind").value=k;
  $("tipo").textContent=k?labels[k]:"";
  const kind=$("kind").value, ver=$("verify").value;
  document.querySelectorAll("[data-for]").forEach(e=>e.hidden=!e.dataset.for.split(" ").includes(kind));
  document.querySelectorAll("[data-verify]").forEach(e=>e.hidden=kind!=="eap"||!e.dataset.verify.split(" ").includes(ver));
}}
$("ssid").addEventListener("change",()=>refresh(true));
$("manuale").addEventListener("input",()=>refresh(true));
$("kind").addEventListener("change",()=>refresh(false));
$("verify").addEventListener("change",()=>refresh(false));
$("certfile").addEventListener("change",()=>{{
  const f=$("certfile").files[0]; if(!f){{$("cert_b64").value="";return;}}
  const r=new FileReader();
  r.onload=()=>{{const b=new Uint8Array(r.result);let s="";for(const x of b)s+=String.fromCharCode(x);
    $("cert_b64").value=btoa(s);}};
  r.readAsArrayBuffer(f);
}});
refresh(true);
</script></body></html>"""

DONE = """<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Fatto</title>
<style>body{{font-family:Georgia,serif;max-width:26rem;margin:2rem auto;padding:0 1.2rem}}</style>
</head><body><h1><i>Mi sto collegando a «{ssid}»…</i></h1>
<p>Fra poco il telefono si scollegherà dalla cornice. Se la connessione riesce,
sulla cornice tornerà l'ultima foto; altrimenti ricomparirà il codice da inquadrare,
con il motivo del problema.</p></body></html>"""


class Portal:
    def __init__(self, networks, error=None, port=80):
        self.networks, self.error, self.port = networks, error, port
        self.choice = None
        self.submitted = threading.Event()
        self.server = None

    def page(self, error=None):
        options = "".join(
            f'<option value="{html.escape(s, True)}" data-kind="{network_kind(sec)}">'
            f'{html.escape(s)} · {sig}%</option>'
            for s, (sig, sec) in self.networks
        ) or '<option value="" data-kind="psk">Nessuna rete trovata: scrivine il nome</option>'
        error = error or self.error
        error = f'<p class="err">{html.escape(error)}</p>' if error else ""
        return PAGE.format(options=options, error=error)

    def parse(self, form):
        """Dati del modulo -> scelta valida, oppure ValueError con il motivo."""
        get = lambda k: form.get(k, [""])[0]  # noqa: E731
        ssid = get("manuale").strip() or get("ssid")
        kind = get("kind") if get("kind") in ("psk", "eap", "aperta") else "psk"
        if not ssid:
            raise ValueError("Scegli una rete o scrivine il nome.")
        choice = {"ssid": ssid, "kind": kind, "password": get("password")}
        if kind == "psk" and len(choice["password"]) < 8:
            raise ValueError("La password di una rete Wi-Fi ha almeno 8 caratteri.")
        if kind == "eap":
            choice.update(
                identity=get("identity").strip(), anon=get("anon").strip(),
                eap=get("eap") if get("eap") in ("peap", "ttls") else "peap",
                phase2=get("phase2") if get("phase2") in ("mschapv2", "pap") else "mschapv2",
                verify=get("verify") if get("verify") in ("cert", "system", "none") else "cert",
                domain=get("domain").strip(),
            )
            if not choice["identity"] or not choice["password"]:
                raise ValueError("Per questa rete servono nome account e password.")
            if choice["verify"] == "cert":
                try:
                    choice["cert_pem"] = parse_cert(get("cert_b64"))
                except (ValueError, TypeError):
                    raise ValueError("Carica un certificato valido (.pem, .cer o .crt), "
                                     "oppure scegli un altro tipo di verifica.") from None
        return choice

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
                self._send(portal.page())

            def do_POST(self):
                length = min(int(self.headers.get("Content-Length") or 0), 512 * 1024)
                form = urllib.parse.parse_qs(self.rfile.read(length).decode(errors="ignore"),
                                             keep_blank_values=True)
                try:
                    choice = portal.parse(form)
                except ValueError as exc:
                    return self._send(portal.page(str(exc)))
                portal.choice = choice
                self._send(DONE.format(ssid=html.escape(choice["ssid"])))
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
    """Un giro di configurazione. True se alla fine la cornice raggiunge Internet,
    altrimenti il messaggio da mostrare al giro successivo."""
    w = cfg["wifi_setup"]
    service("stop")
    networks = scan()
    log.info("Reti visibili: %s", ", ".join(n for n, _ in networks) or "nessuna")
    start_hotspot(w["hotspot_ssid"], w["hotspot_password"])
    portal = Portal(networks, error)
    portal.start()
    screen.setup(error)

    deadline = time.monotonic() + setting(cfg, "retry_minutes") * 60
    while not portal.submitted.wait(10):
        if has_clients():  # qualcuno sta compilando: aspettiamo
            deadline = max(deadline, time.monotonic() + 5 * 60)
        if time.monotonic() > deadline:
            break
    time.sleep(2)  # lascia arrivare la pagina di conferma al telefono
    portal.stop()

    if portal.choice:
        screen.message(f"Mi sto collegando a «{portal.choice['ssid']}»…")
        return try_connect(cfg, portal.choice)

    # nessuno ha configurato nulla: lasciamo provare le reti note
    stop_hotspot()
    if wait_for(lambda: internet_ok(cfg), 90, 5) or try_other_known(cfg):
        return True
    return error


def run(cfg):
    screen = Screen(cfg)
    bad_since, error = None, None
    stop_hotspot()  # se il Pi si era spento in modalità configurazione
    while True:
        now_state = state(cfg)
        if now_state == "online":
            bad_since = None
            time.sleep(30)
            continue
        bad_since = bad_since or time.monotonic()
        waited = (time.monotonic() - bad_since) / 60
        limit = setting(cfg, "after_minutes" if now_state == "offline" else "no_internet_minutes")
        if waited < limit:
            time.sleep(15)
            continue

        if now_state == "limitata":
            log.info("Collegata a %s ma senza Internet da %d minuti", active_wifi(), waited)
            if try_other_known(cfg):
                bad_since = None
                continue
        log.info("Avvio la configurazione Wi-Fi (%s)", now_state)
        while True:
            result = setup_mode(cfg, screen, error)
            if result is True:
                break
            error = result
        error, bad_since = None, None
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
        fake = [("FLATMATES", (78, "WPA2 802.1X")), ("Casa Rossi", (62, "WPA2")),
                ("Ospiti", (30, ""))]
        portal = Portal(fake, args.error, port=args.demo_portal)
        portal.start()
        log.info("Pagina di prova su http://localhost:%d", args.demo_portal)
        portal.submitted.wait()
        c = dict(portal.choice)
        for secret in ("password", "cert_pem"):
            if c.get(secret):
                c[secret] = f"<{len(c[secret])} caratteri>"
        log.info("Scelta: %s", c)
        time.sleep(1)
        portal.stop()
    else:
        run(cfg)


if __name__ == "__main__":
    main()