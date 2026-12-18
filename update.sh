#!/bin/bash
# Scarica l'ultima versione del codice e riavvia i servizi della cornice.
# Uso (anche dal terminale di Raspberry Pi Connect):  ~/dispatch/aggiorna.sh
set -e
cd "$(dirname "$0")"

echo "== Versione attuale: $(git log -1 --format='%h %s')"
git pull --ff-only
echo "== Nuova versione:   $(git log -1 --format='%h %s')"

# controllo veloce: se uno script ha errori di sintassi non riavvio nulla
~/.virtualenvs/pimoroni/bin/python -m py_compile dispatch.py wifi_setup.py

sudo systemctl restart dispatch wifi-setup
sleep 15
echo "== Stato dei servizi"
systemctl is-active dispatch wifi-setup
echo "== Ultime righe del log"
journalctl -u dispatch -n 5 --no-pager