#!/usr/bin/env python3
"""
Monitor di SOLA LETTURA per i mercati "Up or Down" di Polymarket (es. Bitcoin, 5 minuti).

Verifica il "trucco" del video: comprare SUBITO sia "Up" sia "Down" al miglior prezzo
in vendita e spendere meno di 1 $ per coppia, commissioni comprese. A fine mercato una
delle due quote paga 1 $, quindi se la coppia costa meno il guadagno e' garantito.

Lo script NON fa trading: niente chiavi, wallet o login. Legge solo le API pubbliche:
  - https://gamma-api.polymarket.com  (dati del mercato: token, commissioni, orari)
  - https://clob.polymarket.com       (order book: chi vende e a che prezzo)

Uso (PowerShell, dentro questa cartella):
  python monitor.py                         # 30 minuti, Bitcoin 5 minuti
  python monitor.py --minuti 120 --csv log.csv
  python monitor.py --asset eth --durata 15m
Per l'interfaccia grafica: python interfaccia.py
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
USER_AGENT = "polymarket-readonly-monitor/1.0"
DURATE = {"5m": 300, "15m": 900}
ASSET = ["btc", "eth", "sol", "xrp"]
ERRORI_RETE = (urllib.error.URLError, TimeoutError, ConnectionError,
               json.JSONDecodeError, KeyError, ValueError)


# ---------------------------------------------------------------- rete

def http_json(url: str, body: object | None = None, timeout: float = 10.0):
    data = None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# ---------------------------------------------------------------- mercato

@dataclass
class Mercato:
    slug: str
    titolo: str
    token_up: str
    token_down: str
    fee_rate: float
    fee_exp: float
    inizio_ts: int
    fine_ts: float
    min_quote: float = 5.0


def carica_mercato(asset: str, durata: str, inizio_ts: int) -> Mercato | None:
    slug = f"{asset}-updown-{durata}-{inizio_ts}"
    eventi = http_json(f"{GAMMA}/events?slug={slug}")
    if not eventi or not eventi[0].get("markets"):
        return None
    m = eventi[0]["markets"][0]
    esiti = [e.lower() for e in json.loads(m["outcomes"])]
    token = json.loads(m["clobTokenIds"])
    if sorted(esiti) != ["down", "up"] or len(token) != 2:
        raise ValueError(f"Mercato {slug} con esiti inattesi: {esiti}")
    per_esito = dict(zip(esiti, token))
    fs = m.get("feeSchedule") or {}
    fee_rate = float(fs.get("rate", 0.0)) if m.get("feesEnabled") else 0.0
    fine = datetime.fromisoformat(m["endDate"].replace("Z", "+00:00")).timestamp()
    return Mercato(
        slug=slug,
        titolo=m.get("question", slug),
        token_up=per_esito["up"],
        token_down=per_esito["down"],
        fee_rate=fee_rate,
        fee_exp=float(fs.get("exponent", 1)),
        inizio_ts=inizio_ts,
        fine_ts=fine,
        min_quote=float(m.get("orderMinSize") or 5),
    )


def esito_mercato(slug: str) -> str | None:
    """'up' o 'down' se il mercato e' chiuso e risolto, altrimenti None."""
    eventi = http_json(f"{GAMMA}/events?slug={slug}")
    if not eventi or not eventi[0].get("markets"):
        return None
    m = eventi[0]["markets"][0]
    if not m.get("closed"):
        return None
    esiti = [e.lower() for e in json.loads(m["outcomes"])]
    prezzi = [float(p) for p in json.loads(m.get("outcomePrices") or "[]")]
    if len(prezzi) != 2 or sorted(prezzi) != [0.0, 1.0]:
        return None
    return esiti[prezzi.index(1.0)]


def leggi_book(m: Mercato) -> tuple[list, list, list, list]:
    """Ritorna (asks_up, asks_down, bids_up, bids_down) come liste di (prezzo, quantita').
    Asks dal piu' economico, bids dal piu' alto. Una sola richiesta per i due lati."""
    libri = http_json(f"{CLOB}/books", [{"token_id": m.token_up}, {"token_id": m.token_down}])
    per_token = {b["asset_id"]: b for b in libri}

    def livelli(book, lato, decrescente):
        lv = [(float(x["price"]), float(x["size"])) for x in book.get(lato, [])]
        return sorted((x for x in lv if x[1] > 0), reverse=decrescente)

    up, down = per_token.get(m.token_up, {}), per_token.get(m.token_down, {})
    return (livelli(up, "asks", False), livelli(down, "asks", False),
            livelli(up, "bids", True), livelli(down, "bids", True))


# ---------------------------------------------------------------- calcoli

def commissione(prezzo: float, rate: float, esp: float) -> float:
    """Commissione taker per 1 quota, in $. Formula dei docs Polymarket (con esponente 1):
    fee = quote x rate x p x (1 - p). L'esponente lo applichiamo a p x (1 - p)."""
    return rate * (prezzo * (1 - prezzo)) ** esp


def coppie_convenienti(asks_up, asks_down, rate, esp):
    """Scorre i due book insieme: quante coppie Up+Down si possono comprare ADESSO con
    costo (prezzi + commissioni) sotto 1 $, e con che profitto teorico totale."""
    i = j = 0
    resto_u = asks_up[0][1] if asks_up else 0.0
    resto_d = asks_down[0][1] if asks_down else 0.0
    coppie = profitto = 0.0
    while i < len(asks_up) and j < len(asks_down):
        pu, pd = asks_up[i][0], asks_down[j][0]
        costo = pu + pd + commissione(pu, rate, esp) + commissione(pd, rate, esp)
        if costo >= 1:
            break
        q = min(resto_u, resto_d)
        coppie += q
        profitto += q * (1 - costo)
        resto_u -= q
        resto_d -= q
        if resto_u <= 1e-9:
            i += 1
            resto_u = asks_up[i][1] if i < len(asks_up) else 0.0
        if resto_d <= 1e-9:
            j += 1
            resto_d = asks_down[j][1] if j < len(asks_down) else 0.0
    return coppie, profitto


# ---------------------------------------------------------------- statistiche

@dataclass
class Episodio:
    slug: str
    inizio: float
    fine: float
    campioni: int = 1
    ask_up: float = 0.0
    ask_down: float = 0.0
    costo_min: float = 1.0
    coppie_max: float = 0.0
    profitto_max: float = 0.0

    def come_dict(self) -> dict:
        return {"slug": self.slug, "inizio": self.inizio, "fine": self.fine,
                "campioni": self.campioni, "ask_up": self.ask_up, "ask_down": self.ask_down,
                "costo_min": round(self.costo_min, 5), "coppie_max": round(self.coppie_max, 2),
                "profitto_max": round(self.profitto_max, 4)}


@dataclass
class Stat:
    campioni: int = 0
    vuoti: int = 0
    errori: int = 0
    somma_min: float = 9.0
    costo_min: float = 9.0
    sotto_uno: int = 0
    istogramma: Counter = field(default_factory=Counter)
    mercati: set = field(default_factory=set)
    episodi: list = field(default_factory=list)
    aperto: Episodio | None = None

    def tutti_gli_episodi(self) -> list[Episodio]:
        return self.episodi + ([self.aperto] if self.aperto else [])


def ora() -> str:
    return datetime.now().strftime("%H:%M:%S")


# ---------------------------------------------------------------- osservatore

class Osservatore:
    """Fa un controllo alla volta (controlla()) e tiene le statistiche.
    Usato sia dalla riga di comando sia dall'interfaccia grafica."""

    def __init__(self, asset: str = "btc", durata: str = "5m", intervallo: float = 1.0,
                 avvisa=print):
        if asset not in ASSET:
            raise ValueError(f"asset non valido: {asset}")
        if durata not in DURATE:
            raise ValueError(f"durata non valida: {durata}")
        self.asset, self.durata, self.intervallo = asset, durata, intervallo
        self.passo = DURATE[durata]
        self.stat = Stat()
        self.mercato: Mercato | None = None
        self.avvisa = avvisa
        self.avvio = time.time()
        self._mancante: str | None = None
        self._riprova_dopo = 0.0
        # Perche' l'ultimo controllo non ha dato prezzi: None, "mancante" o "vuoto".
        self.motivo: str | None = None
        # Protegge le statistiche: l'interfaccia le legge mentre un altro thread le aggiorna.
        self._lock = threading.Lock()

    def controlla(self, livelli: int = 5) -> dict | None:
        """Un controllo. Ritorna il campione, oppure None se il mercato non e' ancora
        disponibile o il book e' vuoto. Gli errori di rete li solleva al chiamante."""
        t0 = time.time()
        inizio_slot = int(t0) - int(t0) % self.passo
        atteso = f"{self.asset}-updown-{self.durata}-{inizio_slot}"
        if self.mercato is None or self.mercato.slug != atteso:
            if self._mancante == atteso and t0 < self._riprova_dopo:
                return None
            m = carica_mercato(self.asset, self.durata, inizio_slot)
            if m is None:
                if self._mancante != atteso:
                    self.avvisa(f"[{ora()}] Mercato {atteso} non trovato, riprovo...")
                self._mancante, self._riprova_dopo = atteso, t0 + 5
                self.motivo = "mancante"
                return None
            self.mercato, self._mancante = m, None
            with self._lock:
                self.stat.mercati.add(m.slug)
            self.avvisa(f"[{ora()}] Nuovo mercato: {m.titolo}"
                        f"  (commissione taker: rate {m.fee_rate:g})")

        m = self.mercato
        asks_up, asks_down, bids_up, bids_down = leggi_book(m)
        if not asks_up or not asks_down:
            with self._lock:
                self.stat.vuoti += 1
            self.motivo = "vuoto"
            return None
        self.motivo = None

        pu, qu = asks_up[0]
        pd, qd = asks_down[0]
        somma = pu + pd
        fee = commissione(pu, m.fee_rate, m.fee_exp) + commissione(pd, m.fee_rate, m.fee_exp)
        costo = somma + fee
        coppie, profitto = coppie_convenienti(asks_up, asks_down, m.fee_rate, m.fee_exp)
        with self._lock:
            self._registra(t0, m, pu, pd, somma, costo, coppie, profitto)

        return {
            "t": t0, "slug": m.slug, "titolo": m.titolo,
            "asset": self.asset, "durata": self.durata,
            "inizio_ts": m.inizio_ts, "fine_ts": m.fine_ts,
            "fee_rate": m.fee_rate, "fee_exp": m.fee_exp, "min_quote": m.min_quote,
            "ask_up": pu, "qta_up": qu, "ask_down": pd, "qta_down": qd,
            "bid_up": bids_up[0][0] if bids_up else None,
            "bid_down": bids_down[0][0] if bids_down else None,
            "somma": round(somma, 4), "commissioni": round(fee, 5), "costo": round(costo, 5),
            "coppie": round(coppie, 2), "profitto": round(profitto, 4),
            "book_up": asks_up[:livelli], "book_down": asks_down[:livelli],
        }

    def _registra(self, t0, m, pu, pd, somma, costo, coppie, profitto) -> None:
        s = self.stat
        s.campioni += 1
        s.somma_min = min(s.somma_min, somma)
        s.costo_min = min(s.costo_min, costo)
        s.istogramma[round(somma, 2)] += 1
        if somma < 1 - 1e-9:
            s.sotto_uno += 1

        if coppie > 0:
            e = s.aperto
            if e and e.slug == m.slug and t0 - e.fine <= self.intervallo * 3 + 2:
                e.fine, e.campioni = t0, e.campioni + 1
                if costo < e.costo_min:
                    e.costo_min, e.ask_up, e.ask_down = costo, pu, pd
                e.coppie_max = max(e.coppie_max, coppie)
                e.profitto_max = max(e.profitto_max, profitto)
            else:
                if e:
                    s.episodi.append(e)
                s.aperto = Episodio(m.slug, t0, t0, 1, pu, pd, costo, coppie, profitto)
                self.avvisa(f"[{ora()}] OCCASIONE: Up {pu:.2f} + Down {pd:.2f} = {somma:.2f} $"
                            f" -> con commissioni {costo:.3f} $ | {coppie:.0f} coppie"
                            f" | profitto teorico {profitto:.2f} $")
        elif s.aperto:
            s.episodi.append(s.aperto)
            s.aperto = None

    def riepilogo(self) -> dict:
        with self._lock:
            return self._riepilogo()

    def _riepilogo(self) -> dict:
        s = self.stat
        return {
            "asset": self.asset, "durata": self.durata, "intervallo": self.intervallo,
            "avvio": self.avvio, "campioni": s.campioni, "vuoti": s.vuoti, "errori": s.errori,
            "mercati": len(s.mercati), "sotto_uno": s.sotto_uno,
            "somma_min": s.somma_min if s.campioni else None,
            "costo_min": round(s.costo_min, 5) if s.campioni else None,
            "istogramma": {f"{k:.2f}": v for k, v in sorted(s.istogramma.items())},
            "episodi": [e.come_dict() for e in s.tutti_gli_episodi()],
        }


# ---------------------------------------------------------------- riga di comando

def stampa_riepilogo(oss: Osservatore, secondi: float) -> None:
    s = oss.stat
    ep = s.tutti_gli_episodi()
    print("\n" + "=" * 64)
    print("RIEPILOGO")
    print("=" * 64)
    print(f"Durata: {secondi / 60:.1f} minuti, mercati osservati: {len(s.mercati)}")
    print(f"Controlli validi: {s.campioni} (circa uno ogni {oss.intervallo:g} s)"
          f"  | book vuoti: {s.vuoti}  | errori di rete: {s.errori}")
    if not s.campioni:
        print("Nessun dato raccolto.")
        return
    print("\nPrezzo per comprare SUBITO una coppia Up + Down (senza commissioni):")
    print(f"  il piu' basso visto: {s.somma_min:.3f} $")
    tot = sum(s.istogramma.values())
    for somma, n in sorted(s.istogramma.items()):
        barra = "#" * max(1, round(40 * n / tot))
        print(f"  {somma:.2f} $  {n / tot:6.1%}  {barra}")
    print(f"\nVolte in cui la coppia costava meno di 1 $ (prima delle commissioni): "
          f"{s.sotto_uno} su {s.campioni} ({s.sotto_uno / s.campioni:.2%})")
    if not ep:
        print("Occasioni vere (sotto 1 $ anche con le commissioni): NESSUNA.")
    else:
        print(f"Occasioni vere (sotto 1 $ anche con le commissioni): {len(ep)}")
        for e in ep[:20]:
            print(f"  {datetime.fromtimestamp(e.inizio).strftime('%H:%M:%S')}  "
                  f"durata ~{e.fine - e.inizio:.0f}s  costo min {e.costo_min:.3f} $  "
                  f"fino a {e.coppie_max:.0f} coppie  profitto teorico {e.profitto_max:.2f} $")
        if len(ep) > 20:
            print(f"  ... e altre {len(ep) - 20}")
        print(f"  Profitto teorico se le avessi prese TUTTE, per intero, prima di chiunque altro: "
              f"{sum(e.profitto_max for e in ep):.2f} $")
    print("\nNota: con un controllo al secondo non si vedono le occasioni che durano meno;"
          "\nquelle se le prendono i bot piu' veloci, prima che arrivino a te.")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(
        description="Controlla (senza fare trading) se su Polymarket comprare Up + Down costa meno di 1 $.")
    ap.add_argument("--asset", choices=ASSET, default="btc", help="moneta (default: btc)")
    ap.add_argument("--durata", choices=list(DURATE), default="5m", help="durata dei mercati (default: 5m)")
    ap.add_argument("--minuti", type=float, default=30, help="per quanti minuti osservare (default: 30)")
    ap.add_argument("--intervallo", type=float, default=1.0, help="secondi tra un controllo e l'altro (min 0.5, default 1)")
    ap.add_argument("--ogni", type=float, default=15, help="ogni quanti secondi stampare lo stato (default: 15)")
    ap.add_argument("--csv", help="salva ogni controllo in questo file CSV")
    a = ap.parse_args()
    if a.minuti <= 0:
        ap.error("--minuti deve essere maggiore di 0")
    if a.intervallo < 0.5:
        ap.error("--intervallo minimo 0.5 secondi (per non sovraccaricare le API)")

    oss = Osservatore(a.asset, a.durata, a.intervallo)
    file_csv = writer = None
    if a.csv:
        file_csv = open(a.csv, "w", newline="", encoding="utf-8")
        writer = csv.writer(file_csv)
        writer.writerow(["ora_utc", "mercato", "ask_up", "qta_up", "ask_down", "qta_down",
                         "somma_ask", "costo_con_commissioni", "bid_up", "bid_down",
                         "coppie_convenienti", "profitto_teorico"])

    print(f"Monitor di sola lettura: {a.asset.upper()} Up or Down {a.durata}, "
          f"per {a.minuti:g} minuti. Ctrl+C per fermare prima.")
    print("Nessun ordine, nessun login: solo lettura dei prezzi pubblici.\n")

    inizio = time.time()
    fine = inizio + a.minuti * 60
    ultimo_stato = 0.0
    try:
        while time.time() < fine:
            t0 = time.time()
            try:
                c = oss.controlla()
                if c:
                    if writer:
                        writer.writerow([
                            datetime.fromtimestamp(c["t"], timezone.utc).isoformat(timespec="milliseconds"),
                            c["slug"], c["ask_up"], c["qta_up"], c["ask_down"], c["qta_down"],
                            c["somma"], c["costo"], c["bid_up"] or "", c["bid_down"] or "",
                            c["coppie"], c["profitto"]])
                    if t0 - ultimo_stato >= a.ogni:
                        ultimo_stato = t0
                        print(f"[{ora()}] Up {c['ask_up']:.2f} ({c['qta_up']:.0f})"
                              f" + Down {c['ask_down']:.2f} ({c['qta_down']:.0f})"
                              f" = {c['somma']:.2f} $ | con commissioni {c['costo']:.3f} $"
                              f" | chiusura tra {max(0, c['fine_ts'] - t0):.0f}s"
                              f" | occasioni: {len(oss.stat.tutti_gli_episodi())}")
            except ERRORI_RETE as err:
                oss.stat.errori += 1
                if oss.stat.errori <= 5 or oss.stat.errori % 50 == 0:
                    print(f"[{ora()}] Errore ({oss.stat.errori}): {err}")
                time.sleep(2)
            time.sleep(max(0.0, a.intervallo - (time.time() - t0)))
    except KeyboardInterrupt:
        print("\nFermato.")
    finally:
        if file_csv:
            file_csv.close()

    stampa_riepilogo(oss, time.time() - inizio)
    if a.csv:
        print(f"\nDati di ogni controllo salvati in: {a.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
