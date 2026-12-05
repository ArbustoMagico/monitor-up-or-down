#!/usr/bin/env python3
"""
Interfaccia grafica del monitor Polymarket (SOLA LETTURA).

Avvia un piccolo server sul tuo PC (solo 127.0.0.1, non raggiungibile da fuori),
controlla i prezzi in sottofondo e apre la pagina nel browser.
Indipendente dal bot simulato: non legge e non scrive niente fuori da questa cartella.

Uso (PowerShell, dentro questa cartella):
  python interfaccia.py                  # apre http://127.0.0.1:8765
  python interfaccia.py --porta 9000
  python interfaccia.py --non-aprire     # non apre il browser da solo
Ctrl+C nella finestra per fermarlo.

Sul server (24 ore su 24, es. Render), dalla cartella del sito:
  python server/interfaccia.py --non-aprire --host 0.0.0.0 --pagina ../index.html \
      --pin-hash-file pin.hash --origine https://arbustomagico.github.io \
      --ripristina-da https://raw.githubusercontent.com/.../portafoglio-backup.json
  --porta          di default la variabile PORT (la imposta Render), altrimenti 8765
  --pin-hash-file  i comandi (ricomincia, cambia mercato, regole) chiedono il PIN;
                   nel file c'e' solo la sua impronta (crea_pin.py), non il PIN
  --origine        un altro sito che puo' leggere lo stato (e mandare comandi col PIN)
  --sveglia        indirizzo pubblico da visitare ogni 10 minuti, cosi' il servizio gratuito
                   non si addormenta (di default RENDER_EXTERNAL_URL)
  --ripristina-da  se il portafoglio manca (server ripartito da zero), lo riprende da qui
"""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import hmac
import json
import mimetypes
import os
import sys
import threading
import time
import urllib.request
import webbrowser
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from monitor import ASSET, DURATE, ERRORI_RETE, Osservatore, esito_mercato, ora
from simulazione import FILE_CONFIG, FILE_PORTAFOGLIO, Simulatore, salva_regole, valida_regole

CARTELLA = Path(__file__).resolve().parent
PAGINA = CARTELLA / "interfaccia.html"
STORICO_MAX = 3600          # punti tenuti in memoria (1 ora a 1 controllo al secondo)
MINUTI_AMMESSI = (5, 15, 60)
COMANDI = ("/api/imposta", "/api/simulazione/azzera", "/api/regole")
PIN_TENTATIVI = 10          # PIN sbagliati ammessi ogni 10 minuti, poi i comandi si bloccano
SVEGLIA_OGNI = 600          # secondi tra una visita a se stesso e l'altra
AGENTE = "monitor-up-or-down/1.0"


def impronta_pin(pin: str, sale: bytes, giri: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), sale, giri)


class Guardia:
    """Controlla il PIN dei comandi e blocca per 10 minuti dopo troppi errori.
    Il PIN puo' essere in chiaro (file sul PC) o solo come impronta pbkdf2 (file pubblico)."""

    def __init__(self, pin: str | None = None, impronta: str | None = None):
        self.pin = pin
        self.impronta = None
        if impronta:
            nome, giri, sale, valore = impronta.strip().split("$")
            if nome != "pbkdf2_sha256":
                raise ValueError("impronta sconosciuta")
            self.impronta = (int(giri), bytes.fromhex(sale), bytes.fromhex(valore))
        self.lock = threading.Lock()
        self.errori: deque[float] = deque()

    @property
    def attiva(self) -> bool:
        return bool(self.pin or self.impronta)

    def _giusto(self, dato: str) -> bool:
        if self.impronta:
            giri, sale, valore = self.impronta
            return hmac.compare_digest(impronta_pin(dato, sale, giri), valore)
        return hmac.compare_digest(dato.encode(), self.pin.encode())

    def verifica(self, dato: str | None) -> str | None:
        """None se va bene, altrimenti il motivo del rifiuto."""
        if not self.attiva:
            return None
        adesso = time.time()
        with self.lock:
            while self.errori and self.errori[0] < adesso - 600:
                self.errori.popleft()
            if len(self.errori) >= PIN_TENTATIVI:
                return "troppi PIN sbagliati: riprova tra 10 minuti"
            if dato and len(dato) <= 100 and self._giusto(dato):
                return None
            self.errori.append(adesso)
            return "PIN sbagliato"


def scarica_json(url: str, timeout: float = 20, intestazioni: dict | None = None) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": AGENTE, "Cache-Control": "no-cache",
                                               **(intestazioni or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(20_000_000))


def url_api_github(url: str) -> str | None:
    """https://raw.githubusercontent.com/UTENTE/REPO/RAMO/file -> lo stesso file letto dall'API di
    GitHub, che da' sempre l'ultima versione (la copia raw puo' avere fino a 5 minuti di ritardo)."""
    u = urlparse(url)
    parti = u.path.strip("/").split("/", 3)
    if u.netloc != "raw.githubusercontent.com" or len(parti) != 4 or not all(parti):
        return None
    utente, repo, ramo, file = parti
    return f"https://api.github.com/repos/{utente}/{repo}/contents/{file}?ref={ramo}"


def leggi_backup(url: str) -> dict:
    """Scarica il backup: prima dall'API di GitHub (sempre aggiornata), poi dalla copia raw se
    l'API non risponde (per esempio troppe richieste dallo stesso indirizzo). Errore se nessuna va."""
    fonti = [(f"{url}?t={int(time.time())}", None)]
    api = url_api_github(url)
    if api:
        fonti.insert(0, (api, {"Accept": "application/vnd.github.raw",
                               "X-GitHub-Api-Version": "2022-11-28"}))
    errori = []
    for fonte, intestazioni in fonti:
        try:
            b = scarica_json(fonte, intestazioni=intestazioni)
            p = b.get("portafoglio") if isinstance(b, dict) else None
            if not isinstance(p, dict) or p.get("versione") != 1 or "cassa_usd" not in p:
                raise ValueError("backup non valido")
            return b
        except Exception as e:
            errori.append(f"{'API' if intestazioni else 'raw'} {type(e).__name__}: {e}")
    raise OSError("; ".join(errori))


def ripristina(url: str) -> str:
    """Se il portafoglio manca (server nuovo o ripartito), lo riprende dall'ultimo backup.
    Ritorna una frase per il registro."""
    if FILE_PORTAFOGLIO.exists():
        return "Portafoglio trovato sul disco."
    ultimo_errore = ""
    for tentativo in range(5):
        try:
            b = leggi_backup(url)
        except Exception as e:      # rete o formato: riprovo un po' e poi parto da zero
            ultimo_errore = str(e)
            time.sleep(5 * (tentativo + 1))
            continue
        p = b["portafoglio"]
        cfg, errore = valida_regole(b.get("regole"))
        if not errore:
            FILE_CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        p["origine"] = "ripristinato"
        FILE_PORTAFOGLIO.write_text(json.dumps(p, indent=1), encoding="utf-8")
        quando = time.strftime("%d/%m %H:%M", time.localtime(b.get("salvato", 0)))
        return f"Portafoglio ripreso dal backup del {quando}."
    return f"Backup non raggiungibile ({ultimo_errore}): parto da un portafoglio nuovo."


def sveglia(url: str, ferma: threading.Event) -> None:
    """Visita il proprio indirizzo pubblico ogni 10 minuti: i servizi gratuiti si
    addormentano se nessuno li chiama per un po'."""
    while not ferma.wait(SVEGLIA_OGNI):
        try:
            req = urllib.request.Request(f"{url}/api/info", headers={"User-Agent": AGENTE})
            urllib.request.urlopen(req, timeout=30).close()
        except Exception:
            pass


class Stato:
    """Tutto quello che la pagina mostra. Protetto da un lock: lo scrive il thread
    che controlla i prezzi, lo legge il server web."""

    def __init__(self, asset: str, durata: str, intervallo: float):
        self.lock = threading.Lock()
        self.intervallo = intervallo
        self.log: deque[str] = deque(maxlen=50)
        self.sim = Simulatore()          # portafoglio virtuale: resta anche se cambi moneta
        self._ultima_regolazione = 0.0
        self._imposta(asset, durata)

    def _avvisa(self, riga: str) -> None:
        print(riga)
        self.log.append(riga)

    def _imposta(self, asset: str, durata: str) -> None:
        self.oss = Osservatore(asset, durata, self.intervallo, avvisa=self._avvisa)
        self.storico: deque[list] = deque(maxlen=STORICO_MAX)
        self.ultimo: dict | None = None
        self.ultimo_ok = 0.0
        self.errore: str | None = None
        self.generazione = getattr(self, "generazione", 0) + 1

    def cambia(self, asset: str, durata: str) -> None:
        with self.lock:
            if (asset, durata) != (self.oss.asset, self.oss.durata):
                self._imposta(asset, durata)
                self._avvisa(f"[{ora()}] Ora osservo {asset.upper()} {durata}. Statistiche azzerate.")

    def un_controllo(self) -> None:
        with self.lock:
            oss, gen = self.oss, self.generazione
        try:
            c = oss.controlla()       # rete: fuori dal lock, la pagina resta reattiva
            err = None
        except ERRORI_RETE as e:
            c, err = None, f"{type(e).__name__}: {e}"
        with self.lock:
            if gen != self.generazione:
                return                # nel frattempo l'utente ha cambiato moneta/durata
            if err:
                oss.stat.errori += 1
                self.errore = err
                if oss.stat.errori <= 5 or oss.stat.errori % 50 == 0:
                    self._avvisa(f"[{ora()}] Errore di rete ({oss.stat.errori}): {err}")
                return
            self.errore = None
            if c:
                self.ultimo, self.ultimo_ok = c, c["t"]
                self.storico.append([round(c["t"], 2), c["somma"], c["costo"], c["slug"]])
        if c:
            n = len(self.sim.p["operazioni"])
            self.sim.su_campione(c)
            for op in self.sim.p["operazioni"][n:]:
                self._avvisa_lock(f"[{ora()}] Compro (virtuale) {op['quote']:.2f} {op['lato'].capitalize()}"
                                  f" a {op['prezzo']:.2f} $ ({op['fase']}): {op['totale']:.2f} $")

    def _avvisa_lock(self, riga: str) -> None:
        with self.lock:
            self._avvisa(riga)

    def regola_mercati_chiusi(self) -> None:
        """Ogni mercato si chiude appena finisce: le coppie Up + Down pagano subito.
        Ogni 10 s chiede a Polymarket chi ha vinto, per le quote senza coppia."""
        adesso = time.time()
        for r in self.sim.chiudi_finiti(adesso):
            if r["scoperte"] > 0:
                testo = (f"{r['coppie']:.2f} coppie incassate subito ({r['incassato']:.2f} $),"
                         f" {r['scoperte']:.2f} quote {r['lato_scoperto'].capitalize()} senza coppia:"
                         " aspetto chi ha vinto")
            else:
                testo = (f"{r['coppie']:.2f} coppie Up + Down, pagano 1 $ l'una comunque vada:"
                         f" speso {r['speso']:.2f} $, incassato {r['incassato']:.2f} $,"
                         f" risultato {r['risultato']:+.2f} $")
            self._avvisa_lock(f"[{ora()}] Mercato finito: {testo}")
        if adesso - self._ultima_regolazione < 10:
            return
        self._ultima_regolazione = adesso
        for slug in self.sim.da_controllare(adesso):
            try:
                vincitore = esito_mercato(slug)
            except ERRORI_RETE:
                continue
            if vincitore:
                r = self.sim.regola(slug, vincitore)
                if r:
                    self._avvisa_lock(f"[{ora()}] Ha vinto {vincitore.capitalize()}: pagate le quote senza coppia."
                                      f" Mercato chiuso: speso {r['speso']:.2f} $, incassato {r['incassato']:.2f} $,"
                                      f" risultato {r['risultato']:+.2f} $")

    def azzera_portafoglio(self) -> None:
        self.sim.azzera()
        self._avvisa_lock(f"[{ora()}] Portafoglio virtuale ripartito da "
                          f"{self.sim.p['capitale_eur']:g} € ({self.sim.p['capitale_usd']:.2f} $).")

    def backup(self) -> dict:
        with self.sim.lock:
            return {"versione_backup": 1, "salvato": time.time(),
                    "portafoglio": copy.deepcopy(self.sim.p), "regole": dict(self.sim.cfg)}

    def imposta_regole(self, nuove: object) -> str | None:
        """Salva le regole nuove (valgono da subito). Ritorna il motivo se non vanno bene."""
        cfg, errore = salva_regole(nuove)
        if errore:
            return errore
        with self.sim.lock:
            self.sim.cfg = cfg
        self._avvisa_lock(f"[{ora()}] Regole cambiate: fino a {cfg['spesa_max_per_mercato_usd']:g} $ a mercato,"
                          f" primo lato max {cfg['primo_lato_max']:g} $, coppia max {cfg['coppia_max']:g} $.")
        return None

    def istantanea(self, minuti: int) -> dict:
        with self.lock:
            limite = time.time() - minuti * 60
            punti = [p for p in self.storico if p[0] >= limite]
            return {
                "ora": time.time(),
                "asset": self.oss.asset,
                "durata": self.oss.durata,
                "ultimo": self.ultimo,
                "ultimo_ok": self.ultimo_ok,
                "motivo": self.oss.motivo,
                "errore": self.errore,
                "storico": punti,
                "riepilogo": self.oss.riepilogo(),
                "log": list(self.log)[-12:],
                "sim": self.sim.istantanea(),
            }


def ciclo_controlli(stato: Stato, ferma: threading.Event) -> None:
    while not ferma.is_set():
        t0 = time.time()
        stato.un_controllo()
        stato.regola_mercati_chiusi()
        attesa = stato.intervallo - (time.time() - t0)
        if stato.errore:
            attesa = max(attesa, 2.0)
        ferma.wait(max(0.0, attesa))


ESTENSIONI_STATICHE = {".js", ".css", ".svg", ".png", ".ico", ".webmanifest", ".txt"}


def crea_handler(stato: Stato, pagina: Path = PAGINA, guardia: Guardia | None = None,
                 origini: frozenset[str] = frozenset()):
    guardia = guardia or Guardia(None)
    cartella_pagina = pagina.parent

    class Handler(BaseHTTPRequestHandler):
        server_version = "MonitorPolymarket/1.0"

        def log_message(self, *args) -> None:   # niente righe per ogni richiesta
            pass

        def _origine_esterna(self) -> str | None:
            """L'Origin della richiesta, se e' uno dei siti ammessi con --origine."""
            o = self.headers.get("Origin")
            return o if o in origini else None

        def _invia(self, codice: int, corpo: bytes, tipo: str, cache: str = "no-store") -> None:
            compresso = (len(corpo) > 1400 and "gzip" in self.headers.get("Accept-Encoding", ""))
            if compresso:       # meno dati da scaricare per il telefono (e per i limiti gratuiti)
                corpo = gzip.compress(corpo, compresslevel=6)
            self.send_response(codice)
            self.send_header("Content-Type", tipo)
            if compresso:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            o = self._origine_esterna()
            if o:
                self.send_header("Access-Control-Allow-Origin", o)
            self.send_header("Vary", "Accept-Encoding, Origin" if origini else "Accept-Encoding")
            self.end_headers()
            self.wfile.write(corpo)

        def _json(self, codice: int, dati: object) -> None:
            self._invia(codice, json.dumps(dati).encode(), "application/json; charset=utf-8")

        def _file_statico(self, nome: str) -> None:
            """Solo file accanto alla pagina (motore.js e simili), niente sottocartelle."""
            f = cartella_pagina / nome
            if ("/" in nome or "\\" in nome or nome.startswith(".")
                    or f.suffix not in ESTENSIONI_STATICHE or not f.is_file()):
                self._json(404, {"errore": "pagina non trovata"})
                return
            tipo = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            if tipo.startswith("text/") or tipo.endswith("javascript"):
                tipo += "; charset=utf-8"
            self._invia(200, f.read_bytes(), tipo, cache="no-cache")

        def do_OPTIONS(self) -> None:
            # Permesso preliminare del browser per i comandi mandati dal sito su GitHub.
            if not self._origine_esterna() or urlparse(self.path).path not in COMANDI + ("/api/stato",):
                self._invia(403, b"", "text/plain")
                return
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Pin")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                try:
                    corpo = pagina.read_bytes()
                except OSError:
                    self._invia(500, f"{pagina.name} mancante".encode(), "text/plain; charset=utf-8")
                    return
                self._invia(200, corpo, "text/html; charset=utf-8")
            elif url.path == "/api/info":
                self._json(200, {"server": True, "pin": guardia.attiva})
            elif url.path == "/api/backup":
                # Copia completa del portafoglio virtuale (soldi finti): la salva GitHub ogni 15 min.
                self._json(200, stato.backup())
            elif url.path == "/api/stato":
                q = parse_qs(url.query)
                try:
                    minuti = int(q.get("minuti", ["15"])[0])
                except ValueError:
                    minuti = 15
                if minuti not in MINUTI_AMMESSI:
                    minuti = 15
                self._json(200, stato.istantanea(minuti))
            elif url.path == "/favicon.ico":
                self._invia(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
            elif url.path.count("/") == 1 and pagina != PAGINA:
                self._file_statico(url.path[1:])
            else:
                self._json(404, {"errore": "pagina non trovata"})

        def do_POST(self) -> None:
            percorso = urlparse(self.path).path
            if percorso not in COMANDI:
                self._json(404, {"errore": "pagina non trovata"})
                return
            # Accetta solo richieste dalla pagina stessa o dai siti ammessi con --origine.
            host = self.headers.get("Host", "")
            origine = self.headers.get("Origin")
            if origine is not None and origine not in {f"http://{host}", f"https://{host}"} | origini:
                self._json(403, {"errore": "origine non ammessa"})
                return
            rifiuto = guardia.verifica(self.headers.get("X-Pin"))
            if rifiuto:
                self._json(401, {"errore": rifiuto})
                return
            if percorso == "/api/simulazione/azzera":
                stato.azzera_portafoglio()
                self._json(200, {"ok": True})
                return
            try:
                n = min(int(self.headers.get("Content-Length", "0")), 4096)
                dati = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(dati, dict):
                    raise ValueError
                asset, durata = dati.get("asset"), dati.get("durata")
            except (ValueError, AttributeError):
                self._json(400, {"errore": "richiesta non valida"})
                return
            if percorso == "/api/regole":
                errore = stato.imposta_regole(dati)
                self._json(400 if errore else 200, {"errore": errore} if errore else {"ok": True})
                return
            if asset not in ASSET or durata not in DURATE:
                self._json(400, {"errore": "moneta o durata non valida"})
                return
            stato.cambia(asset, durata)
            self._json(200, {"ok": True})

    return Handler


def avvia_server(host: str, porta: int, handler) -> ThreadingHTTPServer:
    # Sul PC prova le porte vicine se quella scelta e' occupata; sul server serve quella esatta.
    porte = range(porta, porta + 10) if host == "127.0.0.1" else (porta,)
    for p in porte:
        try:
            return ThreadingHTTPServer((host, p), handler)
        except OSError:
            continue
    raise SystemExit(f"Nessuna porta libera tra {porta} e {porte[-1]}. Prova con --porta 9000.")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description="Interfaccia del monitor Polymarket (sola lettura).")
    ap.add_argument("--asset", choices=ASSET, default="btc", help="moneta iniziale (default: btc)")
    ap.add_argument("--durata", choices=list(DURATE), default="5m", help="durata iniziale (default: 5m)")
    ap.add_argument("--intervallo", type=float, default=1.0, help="secondi tra un controllo e l'altro (min 0.5)")
    ap.add_argument("--host", default="127.0.0.1",
                    help="indirizzo su cui ascoltare (default 127.0.0.1; 0.0.0.0 solo sul server)")
    ap.add_argument("--porta", type=int, default=int(os.environ.get("PORT", 8765)),
                    help="porta (default: variabile PORT, altrimenti 8765)")
    ap.add_argument("--non-aprire", action="store_true", help="non aprire il browser automaticamente")
    ap.add_argument("--pagina", type=Path, default=PAGINA,
                    help="pagina da mostrare (es. ../index.html); i file accanto vengono serviti")
    ap.add_argument("--pin-file", type=Path, help="file col PIN in chiaro richiesto dai comandi")
    ap.add_argument("--pin-hash-file", type=Path, help="file con l'impronta del PIN (crea_pin.py)")
    ap.add_argument("--origine", action="append", default=[],
                    help="sito esterno ammesso, es. https://arbustomagico.github.io (ripetibile)")
    ap.add_argument("--sveglia", default=os.environ.get("RENDER_EXTERNAL_URL", ""),
                    help="indirizzo pubblico da visitare ogni 10 minuti (default RENDER_EXTERNAL_URL)")
    ap.add_argument("--ripristina-da", default="", help="URL del backup da usare se il portafoglio manca")
    a = ap.parse_args()
    if a.intervallo < 0.5:
        ap.error("--intervallo minimo 0.5 secondi (per non sovraccaricare le API)")
    pagina = (a.pagina if a.pagina.is_absolute() else (CARTELLA / a.pagina)).resolve()
    if not pagina.is_file():
        ap.error(f"pagina non trovata: {pagina}")
    pin = impronta = None
    if a.pin_file:
        try:
            pin = a.pin_file.read_text(encoding="utf-8").strip()
        except OSError as e:
            ap.error(f"--pin-file: {e}")
        if len(pin) < 6:
            ap.error("--pin-file: il PIN deve avere almeno 6 caratteri")
    if a.pin_hash_file:
        f = a.pin_hash_file if a.pin_hash_file.is_absolute() else (CARTELLA / a.pin_hash_file)
        try:
            impronta = f.read_text(encoding="utf-8").strip()
            Guardia(impronta=impronta)
        except (OSError, ValueError) as e:
            ap.error(f"--pin-hash-file: {e}")
    if a.host != "127.0.0.1" and not (pin or impronta):
        ap.error("fuori dal PC serve un PIN (--pin-file o --pin-hash-file)")
    origini = frozenset(o.rstrip("/") for o in a.origine)
    for o in origini:
        if not o.startswith(("https://", "http://")) or o.count("/") != 2:
            ap.error(f"--origine non valida: {o} (serve tipo https://nome.sito)")

    frase_backup = ripristina(a.ripristina_da) if a.ripristina_da else None
    stato = Stato(a.asset, a.durata, a.intervallo)
    if frase_backup:
        stato._avvisa_lock(f"[{ora()}] {frase_backup}")
    guardia = Guardia(pin=pin, impronta=impronta)
    server = avvia_server(a.host, a.porta, crea_handler(stato, pagina, guardia, origini))
    indirizzo = f"http://127.0.0.1:{server.server_address[1]}"

    ferma = threading.Event()
    threading.Thread(target=ciclo_controlli, args=(stato, ferma), daemon=True).start()
    if a.sveglia:
        threading.Thread(target=sveglia, args=(a.sveglia.rstrip("/"), ferma), daemon=True).start()

    print("Monitor Polymarket - SOLA LETTURA (nessun ordine, nessun login)")
    p = stato.sim.p
    print(f"Portafoglio VIRTUALE: {p['capitale_eur']:g} € finti ({p['capitale_usd']:.2f} $),"
          f" salvato in portafoglio.json")
    print(f"Interfaccia: {indirizzo}" if a.host == "127.0.0.1" else f"In ascolto su {a.host}:{a.porta}")
    if guardia.attiva:
        print("I comandi chiedono il PIN.")
    if origini:
        print(f"Siti esterni ammessi: {', '.join(sorted(origini))}")
    if a.sveglia:
        print(f"Sveglia ogni {SVEGLIA_OGNI // 60} minuti: {a.sveglia}")
    print("Ctrl+C per fermare.\n")
    if not a.non_aprire:
        threading.Timer(1.0, webbrowser.open, args=(indirizzo,)).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nFermato.")
    finally:
        ferma.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
