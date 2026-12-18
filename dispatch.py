#!/usr/bin/env python3
"""DispatchPi - cornice e-ink che mostra le foto ricevute via email.

Uso:
  python dispatch.py                          # servizio: ascolta la casella e aggiorna lo schermo
  python dispatch.py --preview foto.jpg --caption "Testo" --out anteprima.png
  python dispatch.py --message "Testo" --out messaggio.png
  python dispatch.py --show foto.jpg --caption "Testo"     # prova diretta sullo schermo
"""
import argparse
import logging
import multiprocessing as mp
import shutil
import subprocess
import tempfile
import time
import tomllib
from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

# Formati che Pillow apre in modo affidabile sul Pi Zero. Tutti gli altri
# (WebP, HEIC, AVIF, sconosciuti...) passano da un convertitore esterno.
PILLOW_SAFE = {"jpeg", "png", "gif", "bmp", "tiff"}
FFMPEG = ["ffmpeg", "-v", "error", "-y", "-i", "{src}", "-frames:v", "1", "{dst}"]
CONVERTERS = {
    "heic": [["heif-convert", "{src}", "{dst}"], FFMPEG],
    "altro": [FFMPEG],
}

BASE = Path(__file__).resolve().parent
NATIVE = (600, 400)  # risoluzione nativa Inky Impression 4" Spectra 6
log = logging.getLogger("dispatch")


# --------------------------------------------------------------------------
# Configurazione
# --------------------------------------------------------------------------
def load_config(path):
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    store = Path(cfg["storage"]["dir"]).expanduser()
    store.mkdir(parents=True, exist_ok=True)
    cfg["storage"]["path"] = store
    return cfg


def canvas_size(cfg):
    w, h = NATIVE
    return (h, w) if cfg["display"]["orientation"] == "portrait" else (w, h)


# --------------------------------------------------------------------------
# Immagini
# --------------------------------------------------------------------------
def fit_photo(data, size):
    """Apre la foto, la raddrizza e la ritaglia al centro alla misura dello schermo."""
    img = Image.open(BytesIO(data))
    req = max(size) * 2
    img.draft("RGB", (req, req))  # decodifica JPEG già ridotta: molto più veloce
    img = ImageOps.exif_transpose(img).convert("RGB")
    return ImageOps.fit(img, size, Image.LANCZOS, centering=(0.5, 0.5))


def _wrap(text, font, max_w, draw):
    lines, cur = [], ""
    for word in text.split():
        test = f"{cur} {word}".strip()
        if draw.textlength(test, font=font) <= max_w or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _fit_line(line, font, max_w, draw):
    while line and draw.textlength(line + "…", font=font) > max_w:
        line = line[:-1].rstrip()
    return line + "…"


def draw_box(img, text, cfg, where="bottom", max_lines=None):
    """Rettangolo bianco con testo centrato. Stile unico per didascalie e messaggi.
    Gli a capo (\\n) nel testo separano i paragrafi."""
    paragraphs = [" ".join(p.split()) for p in (text or "").split("\n") if p.strip()]
    if not paragraphs:
        return img
    c = cfg["caption"]
    font = ImageFont.truetype(c["font"], c["size"])
    draw = ImageDraw.Draw(img)
    if not c.get("antialias", False):
        draw.fontmode = "1"  # testo senza sfumature: resta nitido dopo il dithering
    W, H = img.size
    pad, margin, border = c["padding"], c["margin"], c["border"]
    max_text_w = W - 2 * (margin + pad + border)

    lines = [l for p in paragraphs for l in _wrap(p, font, max_text_w, draw)]
    max_lines = max_lines or c["max_lines"]
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = _fit_line(lines[-1], font, max_text_w, draw)
    lines = [l if draw.textlength(l, font=font) <= max_text_w
             else _fit_line(l, font, max_text_w, draw) for l in lines]

    ascent, descent = font.getmetrics()
    line_h = ascent + descent
    gap = round(c["size"] * c.get("line_spacing", 0.2))
    text_w = max(draw.textlength(l, font=font) for l in lines)
    text_h = len(lines) * line_h + (len(lines) - 1) * gap

    box_w = round(text_w) + 2 * (pad + border)
    box_h = text_h + 2 * (pad + border)
    x0 = (W - box_w) // 2
    if where == "bottom":
        y0 = H - margin - box_h
    elif where == "center":
        y0 = (H - box_h) // 2
    else:  # coordinata y esplicita
        y0 = int(where)
    draw.rectangle([x0, y0, x0 + box_w - 1, y0 + box_h - 1],
                   fill="white", outline="black", width=border)

    y = y0 + border + pad
    for line in lines:
        lw = draw.textlength(line, font=font)
        draw.text((x0 + (box_w - lw) / 2, y), line, font=font, fill="black")
        y += line_h + gap
    return img


def compose(data, caption, cfg):
    return draw_box(fit_photo(data, canvas_size(cfg)), caption, cfg, "bottom")


def image_kind(data):
    """Riconosce il formato dai primi byte del file, senza aprirlo."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"GIF8":
        return "gif"
    if data[:2] == b"BM":
        return "bmp"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"avif", b"avis"):
            return "avif"
        if brand in (b"heic", b"heix", b"mif1", b"msf1", b"hevc", b"heim", b"heis"):
            return "heic"
    return "sconosciuto"


def convert_external(data, kind, timeout=120):
    """Converte in PNG con programmi esterni (processi separati: un loro crash
    non tocca il servizio). Restituisce i byte del PNG oppure None."""
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / f"in.{kind}", Path(tmp) / "out.png"
        src.write_bytes(data)
        for cmd in CONVERTERS.get(kind, CONVERTERS["altro"]):
            if shutil.which(cmd[0]) is None:
                continue
            args = [a.format(src=src, dst=dst) for a in cmd]
            try:
                subprocess.run(args, timeout=timeout, check=True, capture_output=True)
            except (subprocess.SubprocessError, OSError) as exc:
                log.info("%s non è riuscito a convertire il file (%s)", cmd[0], exc)
                continue
            if dst.exists() and dst.stat().st_size:
                return dst.read_bytes()
    return None


def _compose_worker(data, caption, cfg, path):
    compose(data, caption, cfg).save(path)


def safe_compose(data, caption, cfg, path, timeout=180):
    """Compone la foto in un processo separato: se una libreria va in crash
    si perde solo questa foto, non l'intero servizio."""
    p = mp.get_context("fork").Process(target=_compose_worker,
                                       args=(data, caption, cfg, str(path)))
    p.start()
    p.join(timeout)
    if p.is_alive():
        p.terminate()
        p.join()
        return "tempo scaduto"
    if p.exitcode != 0 or not Path(path).exists():
        return f"errore (codice {p.exitcode})"
    return None


def render_any(data, caption, cfg, path):
    """Qualsiasi formato -> PNG composto in `path`. Restituisce None se va tutto
    bene, altrimenti una descrizione del problema."""
    kind = image_kind(data)
    problem = safe_compose(data, caption, cfg, path) if kind in PILLOW_SAFE else "da convertire"
    if problem:
        log.info("Formato %s: %s, provo la conversione esterna", kind, problem)
        converted = convert_external(data, kind)
        problem = (safe_compose(converted, caption, cfg, path)
                   if converted else "nessun convertitore riuscito")
    return problem


def message_screen(text, cfg, base=None):
    """Comunicazioni di servizio (es. Wi-Fi): stesso stile, al centro dello schermo."""
    img = base.copy() if base is not None else Image.new("RGB", canvas_size(cfg), "white")
    return draw_box(img, text, cfg, "center", max_lines=12)


# --------------------------------------------------------------------------
# Schermo
# --------------------------------------------------------------------------
class Display:
    def __init__(self, cfg):
        from inky.auto import auto
        self.inky = auto()
        self.rotation = cfg["display"]["rotation"]
        self.saturation = cfg["display"]["saturation"]
        self.last = cfg["storage"]["path"] / "ultima.png"
        log.info("Schermo rilevato: %s", self.inky.resolution)

    def show(self, img, remember=True):
        if remember:
            img.save(self.last)
        if img.size != tuple(self.inky.resolution):
            img = img.rotate(self.rotation, expand=True)
        try:
            self.inky.set_image(img, saturation=self.saturation)
        except TypeError:
            self.inky.set_image(img)
        t = time.monotonic()
        self.inky.show()
        log.info("Schermo aggiornato in %.1f s", time.monotonic() - t)

    def last_image(self):
        return Image.open(self.last).convert("RGB") if self.last.exists() else None


# --------------------------------------------------------------------------
# Email
# --------------------------------------------------------------------------
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp")


def recipients(msg):
    addrs = set(msg.to) | set(msg.cc)
    addrs |= set(msg.headers.get("delivered-to", ()))
    return {a.strip().lower() for a in addrs}


def is_authentic(msg, cfg):
    if not cfg["email"].get("require_dmarc", True):
        return True
    results = " ".join(msg.headers.get("authentication-results", ())).lower()
    return "dmarc=pass" in results


def images_in(msg):
    """Tutte le immagini della mail, allegate o inline, nell'ordine in cui compaiono."""
    out = []
    for part in msg.obj.walk():
        name = (part.get_filename() or "").lower()
        if part.get_content_maintype() == "image" or name.endswith(IMAGE_EXT):
            data = part.get_payload(decode=True)
            if data:
                out.append(data)
    return out


def find_spam_folder(mb):
    for f in mb.folder.list():
        if "\\Junk" in f.flags:
            return f.name
    return None


class Mailer:
    def __init__(self, cfg, display):
        self.cfg, self.display = cfg, display
        e = cfg["email"]
        self.alias = e["alias"].lower()
        self.whitelist = {a.lower() for a in e["whitelist"]}
        self.store = cfg["storage"]["path"]

    def _classify(self, msg):
        """'mostra', 'ignora' o None (mail non per questa cornice: non si tocca)."""
        if self.alias not in recipients(msg):
            return None
        if msg.from_.lower() not in self.whitelist:
            return "ignora"
        if not is_authentic(msg, self.cfg):
            log.warning("Mail da %s senza DMARC valido: ignorata", msg.from_)
            return "ignora"
        return "mostra" if images_in(msg) else "ignora"

    def _save(self, msg, images):
        """Salva tutte le foto già composte; restituisce i percorsi."""
        stamp = (msg.date or datetime.now()).strftime("%Y%m%d-%H%M%S")
        paths = []
        for i, data in enumerate(images, 1):
            p = self.store / f"{stamp}_{msg.uid}_{i:02d}.png"
            problem = render_any(data, msg.subject, self.cfg, p)
            if problem:
                log.warning("Immagine %d non elaborata (%s): saltata", i, problem)
                continue
            paths.append(p)
        return paths

    def check(self, mb, spam_folder):
        from imap_tools import AND
        e = self.cfg["email"]
        newest = None  # (data, percorso della prima foto)
        for folder in filter(None, ["INBOX", spam_folder]):
            mb.folder.set(folder)
            to_show, to_ignore = [], []
            msgs = sorted(mb.fetch(AND(to=self.alias), mark_seen=False, bulk=True),
                          key=lambda m: m.date)
            for msg in msgs:
                verdict = self._classify(msg)
                if verdict == "mostra":
                    paths = self._save(msg, images_in(msg))
                    log.info("Foto da %s: %d immagini, didascalia %r",
                             msg.from_, len(paths), msg.subject)
                    if not paths:  # nessuna foto utilizzabile: non si riprova all'infinito
                        to_ignore.append(msg.uid)
                        continue
                    if newest is None or msg.date >= newest[0]:
                        newest = (msg.date, paths[0])
                    to_show.append(msg.uid)
                elif verdict == "ignora" and folder == "INBOX":
                    to_ignore.append(msg.uid)
            if to_show:
                mb.move(to_show, e["folder_shown"])
            if to_ignore:
                mb.move(to_ignore, e["folder_ignored"])
        mb.folder.set("INBOX")
        if newest:
            self.display.show(Image.open(newest[1]).convert("RGB"))


# --------------------------------------------------------------------------
# Servizio
# --------------------------------------------------------------------------
def run(cfg):
    from imap_tools import MailBox
    e, m = cfg["email"], cfg["messages"]
    display = Display(cfg)
    mailer = Mailer(cfg, display)
    backoff, offline_since, message_on = 10, None, False

    while True:
        try:
            with MailBox(e["server"]).login(e["user"], e["password"], "INBOX") as mb:
                log.info("Collegato a %s", e["server"])
                backoff, offline_since = 10, None
                if message_on:  # torna la foto dopo un messaggio di errore
                    last = display.last_image()
                    if last is not None:
                        display.show(last, remember=False)
                    message_on = False
                spam = find_spam_folder(mb)
                mailer.check(mb, spam)
                started = time.monotonic()
                while time.monotonic() - started < e["reconnect_minutes"] * 60:
                    if mb.idle.wait(timeout=60):
                        mailer.check(mb, spam)
        except Exception as exc:
            log.warning("Connessione persa (%s). Riprovo tra %d s", exc, backoff)
            offline_since = offline_since or time.monotonic()
            offline_min = (time.monotonic() - offline_since) / 60
            if not message_on and offline_min >= m["offline_after_minutes"]:
                display.show(message_screen(m["offline_text"], cfg, display.last_image()),
                             remember=False)
                message_on = True
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)


def main():
    ap = argparse.ArgumentParser(description="DispatchPi")
    ap.add_argument("--config", default=BASE / "config.toml")
    ap.add_argument("--preview", metavar="FOTO", help="crea un'anteprima senza schermo né email")
    ap.add_argument("--message", metavar="TESTO", help="anteprima di un messaggio di servizio")
    ap.add_argument("--show", metavar="FOTO", help="mostra subito una foto sullo schermo")
    ap.add_argument("--caption", default="")
    ap.add_argument("--out", default="anteprima.png")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(args.config)

    if args.preview or args.show:
        data = Path(args.preview or args.show).read_bytes()
        problem = render_any(data, args.caption, cfg, args.out)
        if problem:
            raise SystemExit(f"Impossibile elaborare la foto: {problem}")
        if args.show:
            Display(cfg).show(Image.open(args.out).convert("RGB"))
        else:
            log.info("Anteprima salvata in %s", args.out)
    elif args.message:
        message_screen(args.message, cfg).save(args.out)
        log.info("Anteprima salvata in %s", args.out)
    else:
        run(cfg)


if __name__ == "__main__":
    main()
