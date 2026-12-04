"""
Portafoglio VIRTUALE: prova la strategia del video con soldi finti e prezzi veri.

Nessun ordine reale: "compra" solo dentro portafoglio.json, ai prezzi in vendita che
Polymarket mostra in quel momento (commissioni comprese), e incassa quando il mercato
viene risolto. Le regole si cambiano in simulazione.json.

La strategia del video ("45 centesimi su sale, 50 su scende"):
  1. Primo lato: quando Up o Down si vende a `primo_lato_max` o meno, compra quello.
  2. Secondo lato: compra l'altro quando la coppia (prezzo medio del primo + prezzo
     dell'altro) costa al massimo `coppia_max`. Da li' in poi, comunque vada, incassa 1 $
     per coppia.
  3. Copertura (`copri_sempre`): se a `copertura_ultimi_secondi` dalla fine la coppia non e'
     completa, compra l'altro lato al prezzo che c'e'. Cosi' ogni mercato finisce con Up e
     Down insieme: il risultato puo' essere positivo o negativo, ma non e' una scommessa.
     Con `copri_sempre` falso il primo lato resta scoperto: si vince o si perde tutto
     quello che si e' speso su quel lato.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from monitor import commissione, http_json

CARTELLA = Path(__file__).resolve().parent
FILE_CONFIG = CARTELLA / "simulazione.json"
FILE_PORTAFOGLIO = CARTELLA / "portafoglio.json"
LATI = ("up", "down")
MAX_OPERAZIONI = 3000
MAX_CHIUSI = 5000

CONFIG_BASE = {
    "capitale_eur": 1000,
    "spesa_max_per_mercato_usd": 50,
    "primo_lato_max": 0.48,
    "coppia_max": 0.95,
    "no_ingresso_ultimi_secondi": 60,
    "copri_sempre": True,
    "copertura_ultimi_secondi": 90,
}
PREZZO_MAX_COPERTURA = 0.99     # in copertura compra a qualsiasi prezzo fino a 0,99 $
QUASI_ZERO = 0.005               # differenze di quote piu' piccole sono arrotondamenti


LIMITI = {
    "capitale_eur": (10, 1_000_000),
    "spesa_max_per_mercato_usd": (1, 1_000_000),
    "primo_lato_max": (0.01, 0.99),
    "coppia_max": (0.02, 1.0),
    "no_ingresso_ultimi_secondi": (0, 3600),
    "copertura_ultimi_secondi": (0, 3600),
}


def valida_regole(letto: object) -> tuple[dict, str | None]:
    """Completa le regole con i valori base e le controlla: (regole, None) oppure (_, motivo)."""
    if not isinstance(letto, dict):
        return {}, "serve un oggetto { ... }"
    cfg = dict(CONFIG_BASE)
    cfg.update({k: v for k, v in letto.items() if k in CONFIG_BASE})
    for chiave, (lo, hi) in LIMITI.items():
        v = cfg[chiave]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
            return cfg, f"'{chiave}' deve essere un numero tra {lo:g} e {hi:g}"
    if not isinstance(cfg["copri_sempre"], bool):
        return cfg, "'copri_sempre' deve essere true o false"
    return cfg, None


def carica_config() -> dict:
    """Legge simulazione.json (lo crea con i valori base se manca) e controlla i valori.
    Se mancano regole nuove le aggiunge al file, lasciando com'erano quelle gia' scritte."""
    if not FILE_CONFIG.exists():
        FILE_CONFIG.write_text(json.dumps(CONFIG_BASE, indent=2), encoding="utf-8")
    try:
        letto = json.loads(FILE_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SystemExit(f"simulazione.json non valido: {e}")
    cfg, errore = valida_regole(letto)
    if errore:
        raise SystemExit(f"simulazione.json: {errore}")
    if set(CONFIG_BASE) - set(letto):
        FILE_CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


def salva_regole(nuove: object) -> tuple[dict, str | None]:
    """Controlla le regole arrivate dalla pagina e, se vanno bene, le scrive in simulazione.json."""
    cfg, errore = valida_regole(nuove)
    if errore:
        return cfg, errore
    _scrivi(FILE_CONFIG, cfg)
    return cfg, None


def tasso_usdc_eur() -> tuple[float, str]:
    """Quanti euro costa 1 USDC (la moneta di Polymarket), dal prezzo pubblico di Kraken."""
    try:
        d = http_json("https://api.kraken.com/0/public/Ticker?pair=USDCEUR")
        r = d["result"]
        tasso = float(r[next(iter(r))]["a"][0])
        if 0.5 < tasso < 1.5:
            return tasso, f"Kraken USDC/EUR del {datetime.now():%d/%m/%Y %H:%M}"
    except Exception:   # rete o formato: usiamo una stima e lo diciamo
        pass
    return 0.92, "stima fissa (Kraken non raggiungibile)"


def _blocca(percorso: Path):
    """Blocco esclusivo sul file, tenuto finche' il programma resta aperto (il sistema
    lo libera da solo alla chiusura). None se un altro programma lo tiene gia'."""
    f = open(percorso, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _scrivi(percorso: Path, dati: dict) -> None:
    tmp = percorso.with_suffix(".tmp")
    tmp.write_text(json.dumps(dati, indent=1), encoding="utf-8")
    os.replace(tmp, percorso)


def _costo(lato: dict) -> float:
    return lato["spesa"] + lato["comm"]


def _valore_posizione(pos: dict) -> float:
    """Quanto vale una posizione aperta: ogni coppia Up + Down paga 1 $ sicuro (il guadagno
    o la perdita si vede subito); le quote senza coppia contano a quanto sono costate."""
    coppie = min(pos["up"]["quote"], pos["down"]["quote"])
    valore = coppie
    for l in LATI:
        lato = pos[l]
        extra = lato["quote"] - coppie
        if extra > 1e-9:
            valore += extra * _costo(lato) / lato["quote"]
    return valore


class Simulatore:
    def __init__(self):
        self._blocco = _blocca(CARTELLA / "portafoglio.lock")
        if self._blocco is None:
            raise SystemExit("Il portafoglio virtuale e' gia' aperto in un'altra interfaccia "
                             "(un'altra finestra, o l'anteprima nell'app Claude). Chiudi quella e riprova.")
        self.lock = threading.RLock()
        self.cfg = carica_config()
        self._prossimo_controllo: dict[str, float] = {}
        self.p = self._carica() or self._nuovo()

    # ------------------------------------------------------------ file
    def _carica(self) -> dict | None:
        if not FILE_PORTAFOGLIO.exists():
            return None
        try:
            p = json.loads(FILE_PORTAFOGLIO.read_text(encoding="utf-8"))
            if p.get("versione") == 1:
                return p
        except (OSError, ValueError):
            pass
        # File rovinato: lo mettiamo da parte invece di cancellarlo.
        FILE_PORTAFOGLIO.replace(FILE_PORTAFOGLIO.with_suffix(f".rovinato-{int(time.time())}.json"))
        return None

    def _nuovo(self) -> dict:
        self.cfg = carica_config()
        tasso, fonte = tasso_usdc_eur()
        usd = self.cfg["capitale_eur"] / tasso
        ora = time.time()
        p = {
            "versione": 1, "creato": ora, "origine": "nuovo",
            "capitale_eur": self.cfg["capitale_eur"], "tasso": tasso, "tasso_fonte": fonte,
            "capitale_usd": usd, "cassa_usd": usd,
            "aperte": {}, "chiusi": [], "operazioni": [], "andamento": [[ora, usd]],
        }
        _scrivi(FILE_PORTAFOGLIO, p)
        return p

    def _salva(self) -> None:
        self.p["operazioni"] = self.p["operazioni"][-MAX_OPERAZIONI:]
        self.p["chiusi"] = self.p["chiusi"][-MAX_CHIUSI:]       # come nel sito (motore.js)
        self.p["andamento"] = self.p["andamento"][-MAX_CHIUSI:]
        _scrivi(FILE_PORTAFOGLIO, self.p)

    def azzera(self) -> None:
        nuovo = self._nuovo()          # rete (Kraken) fuori dal lock
        nuovo["origine"] = "azzerato"  # ripartito apposta: il backup lo puo' sostituire
        with self.lock:
            self.p = nuovo
            self._prossimo_controllo.clear()
            self._salva()

    # ------------------------------------------------------------ strategia
    def su_campione(self, c: dict) -> None:
        """Chiamato a ogni controllo dei prezzi: decide se 'comprare'."""
        with self.lock:
            cfg = self.cfg
            resto = c["fine_ts"] - c["t"]
            if resto <= 1:
                return
            aperte = self.p["aperte"]
            pos = aperte.get(c["slug"])
            libri = {"up": c["book_up"], "down": c["book_down"]}
            obiettivo = cfg["spesa_max_per_mercato_usd"] / cfg["coppia_max"]   # quote per lato
            operazioni_prima = len(self.p["operazioni"])
            copertura = cfg["copri_sempre"] and resto <= cfg["copertura_ultimi_secondi"]
            # Niente nuovi acquisti del primo lato quando poi andrebbero coperti subito a caro prezzo.
            entrata_ok = resto > cfg["no_ingresso_ultimi_secondi"] and not copertura

            # 1) primo lato: il piu' economico tra quelli sotto la soglia
            if entrata_ok and (pos is None or pos["primo"] is None):
                candidati = [(libri[l][0][0], l) for l in LATI
                             if libri[l] and libri[l][0][0] <= cfg["primo_lato_max"]]
                if candidati:
                    lato = min(candidati)[1]
                    pos = pos or self._posizione(c)
                    if self._compra(pos, lato, cfg["primo_lato_max"], obiettivo, c, "primo lato"):
                        pos["primo"] = lato
                        aperte[c["slug"]] = pos
            elif entrata_ok and pos and pos["primo"]:
                lato = pos["primo"]
                manca = obiettivo - pos[lato]["quote"]
                if manca > 0:
                    self._compra(pos, lato, cfg["primo_lato_max"], manca, c, "primo lato")

            # 2) secondo lato: solo se la coppia resta entro coppia_max
            if pos and pos["primo"]:
                primo = pos["primo"]
                altro = "down" if primo == "up" else "up"
                manca = pos[primo]["quote"] - pos[altro]["quote"]
                if manca > 0:
                    medio = pos[primo]["spesa"] / pos[primo]["quote"]
                    manca -= self._compra(pos, altro, cfg["coppia_max"] - medio, manca, c, "secondo lato")

                # 3) copertura: verso la fine compra l'altro lato a qualsiasi prezzo, cosi'
                #    il mercato finisce con Up e Down insieme (niente scommessa).
                #    Sotto il minimo di Polymarket (5 quote) ne compra 5: ne avanza qualcuna.
                if copertura and manca >= 0.01:
                    comprate = self._compra(pos, altro, PREZZO_MAX_COPERTURA,
                                            max(manca, c["min_quote"]), c, "copertura")
                    pos["coperte"] = pos.get("coperte", 0.0) + comprate

            if len(self.p["operazioni"]) != operazioni_prima:
                self._salva()

    def _posizione(self, c: dict) -> dict:
        return {"slug": c["slug"], "asset": c["asset"], "durata": c["durata"],
                "inizio_ts": c["inizio_ts"], "fine_ts": c["fine_ts"], "primo": None, "coperte": 0.0,
                "up": {"quote": 0.0, "spesa": 0.0, "comm": 0.0},
                "down": {"quote": 0.0, "spesa": 0.0, "comm": 0.0}}

    def _compra(self, pos, lato, limite, max_quote, c, fase) -> float:
        """Compra fino a max_quote quote di `lato` ai prezzi in vendita <= limite,
        senza superare la cassa. Ritorna le quote comprate (0 se sotto il minimo)."""
        rate, esp, minimo = c["fee_rate"], c["fee_exp"], c["min_quote"]
        cassa, resto, pezzi = self.p["cassa_usd"], max_quote, []
        for prezzo, qta in c[f"book_{lato}"]:
            if prezzo > limite + 1e-9 or resto <= 0:
                break
            fee_q = commissione(prezzo, rate, esp)
            q = math.floor(min(qta, resto, cassa / (prezzo + fee_q)) * 100) / 100
            if q <= 0:
                break
            pezzi.append((prezzo, q, fee_q))
            resto -= q
            cassa -= q * (prezzo + fee_q)
        totale = sum(q for _, q, _ in pezzi)
        if totale < minimo:
            return 0.0
        for prezzo, q, fee_q in pezzi:
            spesa, comm = q * prezzo, round(q * fee_q, 5)
            self.p["cassa_usd"] -= spesa + comm
            pos[lato]["quote"] += q
            pos[lato]["spesa"] += spesa
            pos[lato]["comm"] += comm
            self.p["operazioni"].append({
                "t": c["t"], "slug": c["slug"], "asset": c["asset"], "lato": lato, "fase": fase,
                "quote": q, "prezzo": prezzo, "comm": comm, "totale": round(spesa + comm, 5)})
        return totale

    # ------------------------------------------------------------ chiusura dei mercati
    def incassa_coppie(self, ora: float) -> list[dict]:
        """Mercati appena finiti con solo coppie Up + Down: incassa subito 1 $ a coppia.
        Chi ha vinto non cambia l'incasso, quindi non serve aspettare Polymarket
        (su Polymarket una coppia Up + Down si riconverte in 1 $ quando vuoi)."""
        with self.lock:
            pronte = [slug for slug, pos in self.p["aperte"].items()
                      if pos["fine_ts"] <= ora
                      and abs(pos["up"]["quote"] - pos["down"]["quote"]) < QUASI_ZERO]
            return [self._chiudi(slug, None) for slug in pronte]

    def da_controllare(self, ora: float) -> list[str]:
        """Mercati finiti da almeno 10 s di cui serve sapere chi ha vinto (al massimo ogni
        15 s ciascuno): quelli con quote senza coppia, e quelli gia' incassati per scriverlo."""
        with self.lock:
            senza = self.p.setdefault("senza_vincitore", [])
            senza[:] = [x for x in senza if ora - x[1] < 3600]   # dopo un'ora lascia perdere
            candidati = [(slug, pos["fine_ts"]) for slug, pos in self.p["aperte"].items()]
            candidati += [tuple(x) for x in senza]
            fuori = []
            for slug, fine in candidati:
                if fine < ora - 10 and ora >= self._prossimo_controllo.get(slug, 0):
                    self._prossimo_controllo[slug] = ora + 15
                    fuori.append(slug)
            return fuori

    def regola(self, slug: str, vincitore: str) -> dict | None:
        """Polymarket ha detto chi ha vinto. Chiude la posizione e ritorna il riepilogo;
        per un mercato gia' incassato scrive solo chi ha vinto e ritorna None."""
        with self.lock:
            self._prossimo_controllo.pop(slug, None)
            if slug in self.p["aperte"]:
                return self._chiudi(slug, vincitore)
            senza = self.p.get("senza_vincitore", [])
            if any(x[0] == slug for x in senza):
                senza[:] = [x for x in senza if x[0] != slug]
                for c in reversed(self.p["chiusi"]):
                    if c["slug"] == slug:
                        c["vincitore"] = vincitore
                        break
                self._salva()
            return None

    def _chiudi(self, slug: str, vincitore: str | None) -> dict:
        """Chiude la posizione. vincitore None: solo coppie, incassa 1 $ a coppia."""
        with self.lock:
            pos = self.p["aperte"].pop(slug)
            up, down = pos["up"], pos["down"]
            speso = _costo(up) + _costo(down)
            coppie = min(up["quote"], down["quote"])
            incasso = pos[vincitore]["quote"] if vincitore else coppie   # 1 $ per quota vincente
            self.p["cassa_usd"] += incasso
            medio = {l: (_costo(pos[l]) / pos[l]["quote"] if pos[l]["quote"] else 0.0) for l in LATI}
            da_coppie = coppie * (1 - medio["up"] - medio["down"])
            lato_scoperto = "up" if up["quote"] > down["quote"] else "down"
            scoperte = abs(up["quote"] - down["quote"])
            if scoperte < QUASI_ZERO:
                scoperte = 0.0
            da_scoperte = (scoperte if lato_scoperto == vincitore else 0) - scoperte * medio[lato_scoperto]
            if vincitore is None:
                self.p.setdefault("senza_vincitore", []).append([slug, pos["fine_ts"]])
            self.p["chiusi"].append({
                "slug": slug, "asset": pos["asset"], "durata": pos["durata"],
                "inizio_ts": pos["inizio_ts"], "fine_ts": pos["fine_ts"], "vincitore": vincitore,
                "quote_up": up["quote"], "quote_down": down["quote"],
                "coppie": round(coppie, 2), "scoperte": round(scoperte, 2),
                "coperte": round(pos.get("coperte", 0.0), 2),
                "lato_scoperto": lato_scoperto if scoperte > 0 else None,
                "speso": round(speso, 4), "incassato": round(incasso, 4),
                "risultato": round(incasso - speso, 4),
                "da_coppie": round(da_coppie, 4), "da_scoperte": round(da_scoperte, 4),
                "commissioni": round(up["comm"] + down["comm"], 4),
            })
            self.p["andamento"].append([time.time(), self._valore_usd()])
            self._salva()
            return self.p["chiusi"][-1]

    # ------------------------------------------------------------ lettura
    def _valore_usd(self) -> float:
        return self.p["cassa_usd"] + sum(_valore_posizione(p) for p in self.p["aperte"].values())

    def istantanea(self) -> dict:
        with self.lock:
            p, cfg = self.p, self.cfg
            tasso = p["tasso"]
            valore = self._valore_usd()
            chiusi = p["chiusi"]
            aperte = []
            for pos in p["aperte"].values():
                up, down = pos["up"], pos["down"]
                speso = _costo(up) + _costo(down)
                aperte.append({
                    "slug": pos["slug"], "asset": pos["asset"], "durata": pos["durata"],
                    "inizio_ts": pos["inizio_ts"], "fine_ts": pos["fine_ts"], "primo": pos["primo"],
                    "coperte": pos.get("coperte", 0.0),
                    "quote_up": up["quote"], "quote_down": down["quote"],
                    "medio_up": up["spesa"] / up["quote"] if up["quote"] else None,
                    "medio_down": down["spesa"] / down["quote"] if down["quote"] else None,
                    "speso": speso,
                    "se_vince_up": up["quote"] - speso,
                    "se_vince_down": down["quote"] - speso,
                })
            return {
                "config": cfg,
                "creato": p["creato"],
                "tasso": tasso, "tasso_fonte": p["tasso_fonte"],
                "capitale_eur": p["capitale_eur"], "capitale_usd": p["capitale_usd"],
                "cassa_usd": p["cassa_usd"],
                "in_gioco_usd": valore - p["cassa_usd"],
                "valore_usd": valore,
                "valore_eur": valore * tasso,
                "risultato_eur": (valore - p["capitale_usd"]) * tasso,
                "mercati_chiusi": len(chiusi),
                "vinti": sum(1 for c in chiusi if c["risultato"] > 0),
                "persi": sum(1 for c in chiusi if c["risultato"] < 0),
                "da_coppie_eur": sum(c["da_coppie"] for c in chiusi) * tasso,
                "da_scoperte_eur": sum(c["da_scoperte"] for c in chiusi) * tasso,
                "commissioni_eur": sum(c["commissioni"] for c in chiusi) * tasso,
                "coperti": sum(1 for c in chiusi if c["scoperte"] < 0.01),
                "aperte": aperte,
                "chiusi": chiusi[-60:][::-1],
                "operazioni": p["operazioni"][-80:][::-1],
                "andamento": [[t, v * tasso] for t, v in p["andamento"][-500:]],
            }
