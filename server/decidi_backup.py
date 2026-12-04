#!/usr/bin/env python3
"""
Decide se il backup appena scaricato dal server puo' sostituire quello salvato su GitHub.

  python decidi_backup.py vecchio.json nuovo.json   -> codice 0 = salva, 1 = non salvare

Non sostituisce un portafoglio buono con uno ripartito da zero per sbaglio (server riavviato
che non e' riuscito a riprendere il backup). Lo sostituisce se e' lo stesso portafoglio piu'
aggiornato, oppure se l'hai fatto ripartire tu col pulsante «Ricomincia».
"""

from __future__ import annotations

import json
import sys


def leggi(percorso: str) -> dict | None:
    try:
        with open(percorso, encoding="utf-8") as f:
            b = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(b, dict):
        return None
    p = b.get("portafoglio")
    if b.get("versione_backup") != 1 or not isinstance(p, dict) or p.get("versione") != 1:
        return None
    if not isinstance(p.get("cassa_usd"), (int, float)) or not isinstance(p.get("creato"), (int, float)):
        return None
    return b


def decidi(vecchio: dict | None, nuovo: dict | None) -> tuple[bool, str]:
    if nuovo is None:
        return False, "backup scaricato non valido"
    if vecchio is None:
        return True, "primo backup"
    pv, pn = vecchio["portafoglio"], nuovo["portafoglio"]
    if pn["creato"] == pv["creato"]:
        if nuovo.get("salvato", 0) < vecchio.get("salvato", 0):
            return False, "il backup salvato e' piu' recente"
        return True, "stesso portafoglio, aggiornato"
    if pn.get("origine") == "azzerato":
        return True, "portafoglio fatto ripartire col pulsante"
    return False, "il server e' ripartito da zero senza riprendere il backup: tengo quello vecchio"


def main() -> int:
    salva, motivo = decidi(leggi(sys.argv[1]), leggi(sys.argv[2]))
    print(("SALVO: " if salva else "NON SALVO: ") + motivo)
    return 0 if salva else 1


if __name__ == "__main__":
    sys.exit(main())
