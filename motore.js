/*
 * Motore del monitor (SOLA LETTURA) e del portafoglio VIRTUALE, tutto nel browser.
 * Stessa logica di monitor.py + simulazione.py + interfaccia.py della versione per PC:
 *   - legge i prezzi pubblici di Polymarket (Gamma per il mercato, CLOB per il book);
 *   - simula la strategia del video con soldi finti, salvati in questo browser;
 *   - nessun ordine vero, nessun login, nessuna chiave.
 * Lavora solo mentre la pagina e' aperta.
 */
"use strict";

const Motore = (() => {
  const GAMMA = "https://gamma-api.polymarket.com";
  const CLOB = "https://clob.polymarket.com";
  const KRAKEN = "https://api.kraken.com/0/public/Ticker?pair=USDCEUR";
  const DURATE = { "5m": 300, "15m": 900 };
  const ASSET = ["btc", "eth", "sol", "xrp"];
  const LATI = ["up", "down"];
  const STORICO_MAX = 3600;          // punti tenuti in memoria (1 ora a 1 controllo al secondo)
  const MAX_OPERAZIONI = 3000;
  const MAX_CHIUSI = 5000;
  const PREZZO_MAX_COPERTURA = 0.99; // in copertura compra a qualsiasi prezzo fino a 0,99 $
  const QUASI_ZERO = 0.005;          // differenze di quote piu' piccole sono arrotondamenti
  const CHIAVE_PORTAFOGLIO = "monitor-updown/portafoglio";
  const CHIAVE_REGOLE = "monitor-updown/regole";
  const CHIAVE_MERCATO = "monitor-updown/mercato";

  const REGOLE_BASE = {
    capitale_eur: 1000,
    spesa_max_per_mercato_usd: 100,
    primo_lato_max: 0.48,
    coppia_max: 0.90,
    limite_coppia: 1.05,
    no_ingresso_ultimi_secondi: 60,
    copri_sempre: true,
    copertura_ultimi_secondi: 90,
  };
  const LIMITI = {
    capitale_eur: [10, 1_000_000],
    spesa_max_per_mercato_usd: [1, 1_000_000],
    primo_lato_max: [0.01, 0.99],
    coppia_max: [0.02, 1.0],
    limite_coppia: [1.0, 2.0],
    no_ingresso_ultimi_secondi: [0, 3600],
    copertura_ultimi_secondi: [0, 3600],
  };

  /* ---------------------------------------------------------------- utilita' */
  let scarto = 0;                                   // ora di Polymarket - ora del telefono
  const adesso = () => Date.now() / 1000 + scarto;
  const ora = () => new Date(adesso() * 1000).toLocaleTimeString("it-IT");
  const dormi = (ms) => new Promise((r) => setTimeout(r, ms));

  function leggi(chiave) {
    try { return JSON.parse(localStorage.getItem(chiave)); } catch { return null; }
  }
  function scrivi(chiave, valore) {
    try { localStorage.setItem(chiave, JSON.stringify(valore)); return true; } catch { return false; }
  }

  async function httpJson(url, body) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 10_000);
    try {
      const r = await fetch(url, {
        method: body ? "POST" : "GET",
        headers: body ? { "Content-Type": "application/json" } : undefined,
        body: body ? JSON.stringify(body) : undefined,
        cache: "no-store",
        signal: ctl.signal,
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return await r.json();
    } finally {
      clearTimeout(timer);
    }
  }

  /* ---------------------------------------------------------------- mercato */
  async function caricaMercato(asset, durata, inizio) {
    const slug = `${asset}-updown-${durata}-${inizio}`;
    const eventi = await httpJson(`${GAMMA}/events?slug=${slug}`);
    if (!Array.isArray(eventi) || !eventi.length || !eventi[0].markets?.length) return null;
    const m = eventi[0].markets[0];
    const esiti = JSON.parse(m.outcomes).map((e) => String(e).toLowerCase());
    const token = JSON.parse(m.clobTokenIds);
    if ([...esiti].sort().join() !== "down,up" || token.length !== 2) {
      throw new Error(`Mercato ${slug} con esiti inattesi`);
    }
    const perEsito = Object.fromEntries(esiti.map((e, i) => [e, String(token[i])]));
    const fs = m.feeSchedule || {};
    const fine = Date.parse(m.endDate) / 1000;
    if (!Number.isFinite(fine)) throw new Error(`Mercato ${slug} senza orario di chiusura`);
    return {
      slug,
      titolo: String(m.question || slug),
      token_up: perEsito.up,
      token_down: perEsito.down,
      fee_rate: m.feesEnabled ? Number(fs.rate ?? 0) : 0,
      fee_exp: Number(fs.exponent ?? 1),
      inizio_ts: inizio,
      fine_ts: fine,
      min_quote: Number(m.orderMinSize) || 5,
    };
  }

  /** "up" o "down" se il mercato e' chiuso e risolto, altrimenti null. */
  async function esitoMercato(slug) {
    const eventi = await httpJson(`${GAMMA}/events?slug=${encodeURIComponent(slug)}`);
    if (!Array.isArray(eventi) || !eventi.length || !eventi[0].markets?.length) return null;
    const m = eventi[0].markets[0];
    if (!m.closed) return null;
    const esiti = JSON.parse(m.outcomes).map((e) => String(e).toLowerCase());
    const prezzi = JSON.parse(m.outcomePrices || "[]").map(Number);
    if (prezzi.length !== 2 || [...prezzi].sort().join() !== "0,1") return null;
    const v = esiti[prezzi.indexOf(1)];
    return v === "up" || v === "down" ? v : null;
  }

  /** [asks_up, asks_down, bids_up, bids_down]: liste di [prezzo, quote].
   *  Asks dal piu' economico, bids dal piu' alto. Una sola richiesta per i due lati. */
  async function leggiBook(m) {
    const libri = await httpJson(`${CLOB}/books`, [{ token_id: m.token_up }, { token_id: m.token_down }]);
    const perToken = {};
    for (const b of Array.isArray(libri) ? libri : []) perToken[b.asset_id] = b;
    const livelli = (book, lato, decrescente) => (book?.[lato] || [])
      .map((x) => [Number(x.price), Number(x.size)])
      .filter((x) => Number.isFinite(x[0]) && x[1] > 0)
      .sort((a, b) => (decrescente ? b[0] - a[0] : a[0] - b[0]));
    const up = perToken[m.token_up], down = perToken[m.token_down];
    return [livelli(up, "asks", false), livelli(down, "asks", false),
            livelli(up, "bids", true), livelli(down, "bids", true)];
  }

  /* ---------------------------------------------------------------- calcoli */
  /** Commissione taker per 1 quota, in $: rate x (p x (1 - p))^esponente. */
  const commissione = (prezzo, rate, esp) => rate * (prezzo * (1 - prezzo)) ** esp;

  /** Quante coppie Up+Down si possono comprare ADESSO sotto 1 $ (commissioni comprese). */
  function coppieConvenienti(asksUp, asksDown, rate, esp) {
    let i = 0, j = 0;
    let restoU = asksUp.length ? asksUp[0][1] : 0, restoD = asksDown.length ? asksDown[0][1] : 0;
    let coppie = 0, profitto = 0;
    while (i < asksUp.length && j < asksDown.length) {
      const pu = asksUp[i][0], pd = asksDown[j][0];
      const costo = pu + pd + commissione(pu, rate, esp) + commissione(pd, rate, esp);
      if (costo >= 1) break;
      const q = Math.min(restoU, restoD);
      coppie += q; profitto += q * (1 - costo);
      restoU -= q; restoD -= q;
      if (restoU <= 1e-9) { i += 1; restoU = i < asksUp.length ? asksUp[i][1] : 0; }
      if (restoD <= 1e-9) { j += 1; restoD = j < asksDown.length ? asksDown[j][1] : 0; }
    }
    return [coppie, profitto];
  }

  const arrotonda = (x, dec) => Math.round(x * 10 ** dec) / 10 ** dec;

  /* ---------------------------------------------------------------- osservatore */
  class Osservatore {
    constructor(asset, durata, avvisa) {
      this.asset = asset; this.durata = durata; this.passo = DURATE[durata];
      this.intervallo = 1;
      this.avvisa = avvisa;
      this.avvio = adesso();
      this.mercato = null;
      this.mancante = null; this.riprovaDopo = 0;
      this.motivo = null;                // null, "mancante" o "vuoto"
      this.stat = { campioni: 0, vuoti: 0, errori: 0, somma_min: 9, costo_min: 9, sotto_uno: 0,
                    istogramma: new Map(), mercati: new Set(), episodi: [], aperto: null };
    }

    async controlla(livelli = 5) {
      const t0 = adesso();
      const inizioSlot = Math.floor(t0) - (Math.floor(t0) % this.passo);
      const atteso = `${this.asset}-updown-${this.durata}-${inizioSlot}`;
      if (!this.mercato || this.mercato.slug !== atteso) {
        if (this.mancante === atteso && t0 < this.riprovaDopo) return null;
        const m = await caricaMercato(this.asset, this.durata, inizioSlot);
        if (!m) {
          if (this.mancante !== atteso) this.avvisa(`[${ora()}] Mercato ${atteso} non trovato, riprovo...`);
          this.mancante = atteso; this.riprovaDopo = t0 + 5;
          this.motivo = "mancante";
          return null;
        }
        this.mercato = m; this.mancante = null;
        this.stat.mercati.add(m.slug);
        this.avvisa(`[${ora()}] Nuovo mercato: ${m.titolo}  (commissione taker: rate ${m.fee_rate})`);
      }
      const m = this.mercato;
      const [asksUp, asksDown, bidsUp, bidsDown] = await leggiBook(m);
      if (!asksUp.length || !asksDown.length) {
        this.stat.vuoti += 1;
        this.motivo = "vuoto";
        return null;
      }
      this.motivo = null;
      const [pu, qu] = asksUp[0], [pd, qd] = asksDown[0];
      const somma = pu + pd;
      const fee = commissione(pu, m.fee_rate, m.fee_exp) + commissione(pd, m.fee_rate, m.fee_exp);
      const costo = somma + fee;
      const [coppie, profitto] = coppieConvenienti(asksUp, asksDown, m.fee_rate, m.fee_exp);
      this.registra(t0, m, pu, pd, somma, costo, coppie, profitto);
      return {
        t: t0, slug: m.slug, titolo: m.titolo, asset: this.asset, durata: this.durata,
        inizio_ts: m.inizio_ts, fine_ts: m.fine_ts,
        fee_rate: m.fee_rate, fee_exp: m.fee_exp, min_quote: m.min_quote,
        ask_up: pu, qta_up: qu, ask_down: pd, qta_down: qd,
        bid_up: bidsUp.length ? bidsUp[0][0] : null,
        bid_down: bidsDown.length ? bidsDown[0][0] : null,
        somma: arrotonda(somma, 4), commissioni: arrotonda(fee, 5), costo: arrotonda(costo, 5),
        coppie: arrotonda(coppie, 2), profitto: arrotonda(profitto, 4),
        book_up: asksUp.slice(0, livelli), book_down: asksDown.slice(0, livelli),
      };
    }

    registra(t0, m, pu, pd, somma, costo, coppie, profitto) {
      const s = this.stat;
      s.campioni += 1;
      s.somma_min = Math.min(s.somma_min, somma);
      s.costo_min = Math.min(s.costo_min, costo);
      const k = (Math.round(somma * 100) / 100).toFixed(2);
      s.istogramma.set(k, (s.istogramma.get(k) || 0) + 1);
      if (somma < 1 - 1e-9) s.sotto_uno += 1;
      if (coppie > 0) {
        const e = s.aperto;
        if (e && e.slug === m.slug && t0 - e.fine <= this.intervallo * 3 + 2) {
          e.fine = t0; e.campioni += 1;
          if (costo < e.costo_min) { e.costo_min = costo; e.ask_up = pu; e.ask_down = pd; }
          e.coppie_max = Math.max(e.coppie_max, coppie);
          e.profitto_max = Math.max(e.profitto_max, profitto);
        } else {
          if (e) s.episodi.push(e);
          s.aperto = { slug: m.slug, inizio: t0, fine: t0, campioni: 1, ask_up: pu, ask_down: pd,
                       costo_min: costo, coppie_max: coppie, profitto_max: profitto };
          this.avvisa(`[${ora()}] OCCASIONE: Up ${pu.toFixed(2)} + Down ${pd.toFixed(2)} = ${somma.toFixed(2)} $`
                      + ` -> con commissioni ${costo.toFixed(3)} $ | ${Math.round(coppie)} coppie`
                      + ` | profitto teorico ${profitto.toFixed(2)} $`);
        }
      } else if (s.aperto) {
        s.episodi.push(s.aperto);
        s.aperto = null;
      }
    }

    riepilogo() {
      const s = this.stat;
      const isto = {};
      for (const k of [...s.istogramma.keys()].sort()) isto[k] = s.istogramma.get(k);
      const episodi = s.episodi.concat(s.aperto ? [s.aperto] : []).map((e) => ({
        ...e, costo_min: arrotonda(e.costo_min, 5), coppie_max: arrotonda(e.coppie_max, 2),
        profitto_max: arrotonda(e.profitto_max, 4) }));
      return {
        asset: this.asset, durata: this.durata, intervallo: this.intervallo, avvio: this.avvio,
        campioni: s.campioni, vuoti: s.vuoti, errori: s.errori, mercati: s.mercati.size,
        sotto_uno: s.sotto_uno,
        somma_min: s.campioni ? s.somma_min : null,
        costo_min: s.campioni ? arrotonda(s.costo_min, 5) : null,
        istogramma: isto, episodi,
      };
    }
  }

  /* ---------------------------------------------------------------- regole */
  const NOMI_REGOLE = {
    capitale_eur: "il capitale", spesa_max_per_mercato_usd: "la spesa per mercato",
    primo_lato_max: "il prezzo del primo lato", coppia_max: "il prezzo della coppia",
    limite_coppia: "il limite di perdita della coppia",
    no_ingresso_ultimi_secondi: "i secondi senza nuovi ingressi", copertura_ultimi_secondi: "i secondi della copertura",
  };
  const numeroIt = (x) => x.toLocaleString("it-IT");

  /** Controlla le regole: ritorna [regole, null] oppure [null, "messaggio d'errore"]. */
  function validaRegole(grezze) {
    const r = { ...REGOLE_BASE, ...(grezze || {}) };
    for (const [k, [lo, hi]] of Object.entries(LIMITI)) {
      const v = r[k];
      if (typeof v !== "number" || !Number.isFinite(v) || v < lo || v > hi) {
        return [null, `${NOMI_REGOLE[k]} deve essere un numero tra ${numeroIt(lo)} e ${numeroIt(hi)}`];
      }
    }
    if (typeof r.copri_sempre !== "boolean") return [null, `"copri_sempre" deve essere vero o falso`];
    return [r, null];
  }

  /* ---------------------------------------------------------------- portafoglio virtuale */
  const costoLato = (l) => l.spesa + l.comm;

  /** Valore di una posizione aperta: ogni coppia Up + Down paga 1 $ sicuro; le quote
   *  senza coppia contano a quanto sono costate. */
  function valorePosizione(pos) {
    const coppie = Math.min(pos.up.quote, pos.down.quote);
    let valore = coppie;
    for (const l of LATI) {
      const extra = pos[l].quote - coppie;
      if (extra > 1e-9) valore += extra * costoLato(pos[l]) / pos[l].quote;
    }
    return valore;
  }

  async function tassoUsdcEur() {
    try {
      const d = await httpJson(KRAKEN);
      const r = d.result[Object.keys(d.result)[0]];
      const tasso = Number(r.a[0]);
      if (tasso > 0.5 && tasso < 1.5) {
        const quando = new Date().toLocaleString("it-IT", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
        return [tasso, `Kraken USDC/EUR del ${quando}`];
      }
    } catch { /* rete o formato: usiamo una stima e lo diciamo */ }
    return [0.92, "stima fissa (Kraken non raggiungibile)"];
  }

  class Simulatore {
    constructor() {
      const [r] = validaRegole(leggi(CHIAVE_REGOLE));
      this.cfg = r || { ...REGOLE_BASE };
      this.prossimoControllo = new Map();
      const p = leggi(CHIAVE_PORTAFOGLIO);
      this.p = p && p.versione === 1 ? p : null;
      if (this.p) this.aggiornaFormato();
      this.salvataggioOk = true;
    }

    /** Portafogli salvati dalle versioni di prima: i mercati gia' incassati di cui
     *  mancava solo il vincitore passano nella lista da_risolvere. */
    aggiornaFormato() {
      const lista = (this.p.da_risolvere ||= []);
      for (const [slug, fine] of this.p.senza_vincitore || []) {
        lista.push({ slug, fine_ts: fine, lato: "up", quote: 0, costo: 0 });
      }
      delete this.p.senza_vincitore;
    }

    async prepara() {
      if (!this.p) this.p = await this.nuovo();
    }

    async nuovo() {
      const [tasso, fonte] = await tassoUsdcEur();
      const usd = this.cfg.capitale_eur / tasso;
      const t = adesso();
      const p = { versione: 1, creato: t, capitale_eur: this.cfg.capitale_eur, tasso, tasso_fonte: fonte,
                  capitale_usd: usd, cassa_usd: usd, aperte: {}, chiusi: [], operazioni: [], andamento: [[t, usd]] };
      this.salvataggioOk = scrivi(CHIAVE_PORTAFOGLIO, p);
      return p;
    }

    salva() {
      this.p.operazioni = this.p.operazioni.slice(-MAX_OPERAZIONI);
      this.p.chiusi = this.p.chiusi.slice(-MAX_CHIUSI);
      this.p.andamento = this.p.andamento.slice(-MAX_CHIUSI);
      this.salvataggioOk = scrivi(CHIAVE_PORTAFOGLIO, this.p);
    }

    async azzera() {
      this.p = await this.nuovo();
      this.prossimoControllo.clear();
    }

    impostaRegole(grezze) {
      const [r, errore] = validaRegole(grezze);
      if (errore) return errore;
      this.cfg = r;
      scrivi(CHIAVE_REGOLE, r);
      return null;
    }

    /** Chiamato a ogni controllo dei prezzi: decide se "comprare". */
    suCampione(c) {
      if (!this.p) return;
      const cfg = this.cfg;
      const resto = c.fine_ts - c.t;
      if (resto <= 1) return;
      const aperte = this.p.aperte;
      let pos = aperte[c.slug];
      const libri = { up: c.book_up, down: c.book_down };
      const obiettivo = cfg.spesa_max_per_mercato_usd / cfg.coppia_max;   // quote per lato
      const primaOperazioni = this.p.operazioni.length;
      const copertura = cfg.copri_sempre && resto <= cfg.copertura_ultimi_secondi;
      // Niente nuovi acquisti del primo lato quando poi andrebbero coperti subito a caro prezzo.
      const entrataOk = resto > cfg.no_ingresso_ultimi_secondi && !copertura;

      // 1) primo lato: il piu' economico tra quelli sotto la soglia
      if (entrataOk && (!pos || !pos.primo)) {
        const candidati = LATI.filter((l) => libri[l].length && libri[l][0][0] <= cfg.primo_lato_max)
          .map((l) => [libri[l][0][0], l]).sort((a, b) => a[0] - b[0] || (a[1] < b[1] ? -1 : 1));
        if (candidati.length) {
          const lato = candidati[0][1];
          pos = pos || this.posizione(c);
          if (this.compra(pos, lato, cfg.primo_lato_max, obiettivo, c, "primo lato")) {
            pos.primo = lato;
            aperte[c.slug] = pos;
          }
        }
      } else if (entrataOk && pos && pos.primo && !pos.limitato) {
        const manca = obiettivo - pos[pos.primo].quote;
        if (manca > 0) this.compra(pos, pos.primo, cfg.primo_lato_max, manca, c, "primo lato");
      }

      // 2) secondo lato: solo se la coppia resta entro coppia_max
      if (pos && pos.primo) {
        const primo = pos.primo, altro = primo === "up" ? "down" : "up";
        let manca = pos[primo].quote - pos[altro].quote;
        if (manca > 0) {
          const medio = pos[primo].spesa / pos[primo].quote;
          manca -= this.compra(pos, altro, cfg.coppia_max - medio, manca, c, "secondo lato");
          // 3) limite di perdita: se la coppia costerebbe gia' limite_coppia o di piu',
          //    compra subito l'altro lato (perdita piccola adesso invece di una grande dopo).
          const ask = libri[altro].length ? libri[altro][0][0] : null;
          if (manca >= 1 && !copertura && ask !== null && medio + ask >= cfg.limite_coppia - 1e-9) {
            const comprate = this.compra(pos, altro, PREZZO_MAX_COPERTURA, Math.max(manca, c.min_quote), c, "limite");
            if (comprate) {
              pos.limitato = true;
              pos.coperte = (pos.coperte || 0) + comprate;
              manca -= comprate;
            }
          }
          // 4) copertura: verso la fine compra l'altro lato a qualsiasi prezzo, cosi'
          //    il mercato finisce con Up e Down insieme (niente scommessa).
          //    Sotto il minimo di Polymarket (5 quote) ne compra 5: ne avanza qualcuna.
          if (copertura && manca >= 1) {   // per meno di una quota non conviene comprarne 5
            const comprate = this.compra(pos, altro, PREZZO_MAX_COPERTURA, Math.max(manca, c.min_quote), c, "copertura");
            pos.coperte = (pos.coperte || 0) + comprate;
          }
        }
      }
      if (this.p.operazioni.length !== primaOperazioni) this.salva();
    }

    posizione(c) {
      return { slug: c.slug, asset: c.asset, durata: c.durata, inizio_ts: c.inizio_ts, fine_ts: c.fine_ts,
               primo: null, coperte: 0,
               up: { quote: 0, spesa: 0, comm: 0 }, down: { quote: 0, spesa: 0, comm: 0 } };
    }

    /** Compra fino a maxQuote quote di `lato` ai prezzi in vendita <= limite, senza superare
     *  la cassa. Ritorna le quote comprate (0 se sotto il minimo di Polymarket). */
    compra(pos, lato, limite, maxQuote, c, fase) {
      const rate = c.fee_rate, esp = c.fee_exp, minimo = c.min_quote;
      let cassa = this.p.cassa_usd, resto = maxQuote;
      const pezzi = [];
      for (const [prezzo, qta] of c[`book_${lato}`]) {
        if (prezzo > limite + 1e-9 || resto <= 0) break;
        const feeQ = commissione(prezzo, rate, esp);
        const q = Math.floor(Math.min(qta, resto, cassa / (prezzo + feeQ)) * 100 + 1e-6) / 100;
        if (q <= 0) break;
        pezzi.push([prezzo, q, feeQ]);
        resto -= q;
        cassa -= q * (prezzo + feeQ);
      }
      const totale = pezzi.reduce((a, [, q]) => a + q, 0);
      if (totale < minimo) return 0;
      for (const [prezzo, q, feeQ] of pezzi) {
        const spesa = q * prezzo, comm = arrotonda(q * feeQ, 5);
        this.p.cassa_usd -= spesa + comm;
        pos[lato].quote += q; pos[lato].spesa += spesa; pos[lato].comm += comm;
        this.p.operazioni.push({ t: c.t, slug: c.slug, asset: c.asset, lato, fase, quote: q, prezzo,
                                 comm, totale: arrotonda(spesa + comm, 5) });
      }
      return totale;
    }

    /** Chiude ogni mercato nel momento in cui finisce. Le coppie Up + Down pagano 1 $ l'una
     *  comunque vada, quindi si incassano subito. Le quote senza coppia aspettano il vincitore. */
    chiudiFiniti(t) {
      if (!this.p) return [];
      const finiti = Object.keys(this.p.aperte).filter((slug) => this.p.aperte[slug].fine_ts <= t);
      return finiti.map((slug) => this.chiudi(slug));
    }

    chiudi(slug) {
      const pos = this.p.aperte[slug];
      delete this.p.aperte[slug];
      const up = pos.up, down = pos.down;
      const speso = costoLato(up) + costoLato(down);
      const coppie = Math.min(up.quote, down.quote);
      const medio = Object.fromEntries(LATI.map((l) => [l, pos[l].quote ? costoLato(pos[l]) / pos[l].quote : 0]));
      const lato = up.quote > down.quote ? "up" : "down";
      let scoperte = Math.abs(up.quote - down.quote);
      if (scoperte < QUASI_ZERO) scoperte = 0;
      const costoScoperte = scoperte * medio[lato];
      this.p.cassa_usd += coppie;                       // 1 $ per coppia, subito
      (this.p.da_risolvere ||= []).push({ slug, fine_ts: pos.fine_ts, lato, quote: scoperte, costo: costoScoperte });
      const r = {
        slug, asset: pos.asset, durata: pos.durata, inizio_ts: pos.inizio_ts, fine_ts: pos.fine_ts,
        vincitore: null,                 // lo dice Polymarket dopo 1-6 minuti
        in_attesa: scoperte > 0,         // quote senza coppia non ancora pagate
        quote_up: up.quote, quote_down: down.quote,
        coppie: arrotonda(coppie, 2), scoperte: arrotonda(scoperte, 2), coperte: arrotonda(pos.coperte || 0, 2),
        lato_scoperto: scoperte > 0 ? lato : null,
        speso: arrotonda(speso, 4), incassato: arrotonda(coppie, 4),
        // per ora le quote senza coppia contano a quanto sono costate
        risultato: arrotonda(coppie + costoScoperte - speso, 4),
        da_coppie: arrotonda(coppie * (1 - medio.up - medio.down), 4), da_scoperte: 0,
        commissioni: arrotonda(up.comm + down.comm, 4),
      };
      this.p.chiusi.push(r);
      this.p.andamento.push([adesso(), this.valoreUsd()]);
      this.salva();
      return r;
    }

    /** Mercati chiusi da almeno 10 s di cui non si sa ancora chi ha vinto (al massimo ogni
     *  15 s ciascuno). Se non ci sono quote da pagare, dopo un'ora lascia perdere. */
    daControllare(t) {
      if (!this.p) return [];
      this.p.da_risolvere = (this.p.da_risolvere || []).filter((x) => x.quote > 0 || t - x.fine_ts < 3600);
      const fuori = [];
      for (const x of this.p.da_risolvere) {
        if (x.fine_ts < t - 10 && t >= (this.prossimoControllo.get(x.slug) || 0)) {
          this.prossimoControllo.set(x.slug, t + 15);
          fuori.push(x.slug);
        }
      }
      return fuori;
    }

    /** Polymarket ha detto chi ha vinto: lo scrive e paga le quote senza coppia rimaste.
     *  Ritorna il riepilogo del mercato se c'erano quote da pagare, altrimenti null. */
    regola(slug, vincitore) {
      this.prossimoControllo.delete(slug);
      const lista = this.p.da_risolvere || [];
      const x = lista.find((y) => y.slug === slug);
      if (!x) return null;
      this.p.da_risolvere = lista.filter((y) => y !== x);
      const vinte = x.lato === vincitore ? x.quote : 0;
      this.p.cassa_usd += vinte;
      const c = [...this.p.chiusi].reverse().find((y) => y.slug === slug);
      if (c) {
        c.vincitore = vincitore;
        if (x.quote > 0) {
          c.in_attesa = false;
          c.incassato = arrotonda(c.incassato + vinte, 4);
          c.da_scoperte = arrotonda(vinte - x.costo, 4);
          c.risultato = arrotonda(c.risultato + vinte - x.costo, 4);
        }
      }
      if (x.quote > 0) this.p.andamento.push([adesso(), this.valoreUsd()]);
      this.salva();
      return x.quote > 0 ? c || null : null;
    }

    valoreUsd() {
      // le quote senza coppia in attesa del risultato contano a quanto sono costate
      const inAttesa = (this.p.da_risolvere || []).reduce((a, x) => a + x.costo, 0);
      return this.p.cassa_usd + inAttesa + Object.values(this.p.aperte).reduce((a, pos) => a + valorePosizione(pos), 0);
    }

    istantanea() {
      if (!this.p) return null;
      const p = this.p, tasso = p.tasso, valore = this.valoreUsd(), chiusi = p.chiusi;
      const somma = (f) => chiusi.reduce((a, c) => a + f(c), 0);
      const riassunto = riassuntoChiusi(chiusi);
      return {
        config: this.cfg, creato: p.creato, tasso, tasso_fonte: p.tasso_fonte,
        capitale_eur: p.capitale_eur, capitale_usd: p.capitale_usd, cassa_usd: p.cassa_usd,
        in_gioco_usd: valore - p.cassa_usd, valore_usd: valore, valore_eur: valore * tasso,
        risultato_eur: (valore - p.capitale_usd) * tasso,
        mercati_chiusi: chiusi.length,
        vinti: chiusi.filter((c) => c.risultato > 0 && !c.in_attesa).length,
        persi: chiusi.filter((c) => c.risultato < 0 && !c.in_attesa).length,
        in_attesa: chiusi.filter((c) => c.in_attesa).length,
        da_coppie_eur: somma((c) => c.da_coppie) * tasso,
        da_scoperte_eur: somma((c) => c.da_scoperte) * tasso,
        commissioni_eur: somma((c) => c.commissioni) * tasso,
        coperti: chiusi.filter((c) => c.scoperte < 0.01).length,
        statistiche: riassunto[0], per_giorno: riassunto[1].slice(0, 60),
        aperte: Object.values(p.aperte).map((pos) => {
          const speso = costoLato(pos.up) + costoLato(pos.down);
          return {
            slug: pos.slug, asset: pos.asset, durata: pos.durata, inizio_ts: pos.inizio_ts, fine_ts: pos.fine_ts,
            primo: pos.primo, coperte: pos.coperte || 0, limitato: !!pos.limitato,
            quote_up: pos.up.quote, quote_down: pos.down.quote,
            medio_up: pos.up.quote ? pos.up.spesa / pos.up.quote : null,
            medio_down: pos.down.quote ? pos.down.spesa / pos.down.quote : null,
            speso, se_vince_up: pos.up.quote - speso, se_vince_down: pos.down.quote - speso,
          };
        }),
        chiusi: chiusi.slice(-60).reverse(),
        operazioni: p.operazioni.slice(-80).reverse(),
        andamento: p.andamento.slice(-500).map(([t, v]) => [t, v * tasso]),
        salvataggio_ok: this.salvataggioOk,
      };
    }
  }

  /* Statistiche su TUTTI i mercati chiusi e risultato giorno per giorno (ora del browser),
     come riassunto_chiusi() in simulazione.py. Chi aspetta il vincitore non conta come vinto o perso. */
  function riassuntoChiusi(chiusi) {
    const finiti = chiusi.filter((c) => !c.in_attesa);
    const vinti = finiti.filter((c) => c.risultato > 0).map((c) => c.risultato);
    const persi = finiti.filter((c) => c.risultato < 0).map((c) => c.risultato);
    const somma = (a) => a.reduce((x, y) => x + y, 0);
    const stat = {
      finiti: finiti.length, vinti: vinti.length, persi: persi.length,
      pari: finiti.length - vinti.length - persi.length,
      somma_vinti_usd: somma(vinti), somma_persi_usd: somma(persi),
      migliore_usd: vinti.length ? Math.max(...vinti) : null,
      peggiore_usd: persi.length ? Math.min(...persi) : null,
      persi_scoperti: finiti.filter((c) => c.risultato < 0 && (c.scoperte || 0) >= 0.01).length,
    };
    const giorni = new Map();
    const due = (n) => String(n).padStart(2, "0");
    for (const c of chiusi) {
      const t = new Date(c.fine_ts * 1000);
      const g = `${t.getFullYear()}-${due(t.getMonth() + 1)}-${due(t.getDate())}`;
      if (!giorni.has(g)) giorni.set(g, { giorno: g, mercati: 0, vinti: 0, persi: 0, in_attesa: 0, risultato_usd: 0 });
      const d = giorni.get(g);
      d.mercati += 1;
      if (c.in_attesa) { d.in_attesa += 1; continue; }
      d.risultato_usd += c.risultato;
      if (c.risultato > 0) d.vinti += 1;
      else if (c.risultato < 0) d.persi += 1;
    }
    const perGiorno = [...giorni.values()].sort((a, b) => (a.giorno < b.giorno ? 1 : -1));
    return [stat, perGiorno];
  }

  /* ---------------------------------------------------------------- stato (come interfaccia.py) */
  class Stato {
    constructor() {
      this.log = [];
      this.sim = new Simulatore();
      this.ultimaRegolazione = 0;
      this.generazione = 0;
      const m = leggi(CHIAVE_MERCATO) || {};
      this.imposta(ASSET.includes(m.asset) ? m.asset : "btc", m.durata in DURATE ? m.durata : "5m");
    }

    avvisa(riga) {
      this.log.push(riga);
      if (this.log.length > 50) this.log.shift();
    }

    imposta(asset, durata) {
      this.oss = new Osservatore(asset, durata, (r) => this.avvisa(r));
      this.storico = [];
      this.ultimo = null; this.ultimoOk = 0; this.errore = null;
      this.generazione += 1;
    }

    cambia(asset, durata) {
      if (!ASSET.includes(asset) || !(durata in DURATE)) return;
      if (asset === this.oss.asset && durata === this.oss.durata) return;
      this.imposta(asset, durata);
      scrivi(CHIAVE_MERCATO, { asset, durata });
      this.avvisa(`[${ora()}] Ora osservo ${asset.toUpperCase()} ${durata}. Statistiche azzerate.`);
    }

    async unControllo() {
      const oss = this.oss, gen = this.generazione;
      let c = null, err = null;
      try {
        c = await oss.controlla();
      } catch (e) {
        err = e?.name === "AbortError" ? "Polymarket non risponde (10 s)" : String(e?.message || e);
      }
      if (gen !== this.generazione) return;   // nel frattempo e' stata cambiata moneta/durata
      if (err) {
        oss.stat.errori += 1;
        this.errore = err;
        if (oss.stat.errori <= 5 || oss.stat.errori % 50 === 0) {
          this.avvisa(`[${ora()}] Errore di rete (${oss.stat.errori}): ${err}`);
        }
        return;
      }
      this.errore = null;
      if (!c) return;
      this.ultimo = c; this.ultimoOk = c.t;
      this.storico.push([arrotonda(c.t, 2), c.somma, c.costo, c.slug]);
      if (this.storico.length > STORICO_MAX) this.storico.shift();
      const n = this.sim.p ? this.sim.p.operazioni.length : 0;
      this.sim.suCampione(c);
      for (const op of this.sim.p ? this.sim.p.operazioni.slice(n) : []) {
        this.avvisa(`[${ora()}] Compro (virtuale) ${op.quote.toFixed(2)} ${op.lato === "up" ? "Up" : "Down"}`
                    + ` a ${op.prezzo.toFixed(2)} $ (${op.fase}): ${op.totale.toFixed(2)} $`);
      }
    }

    /** Ogni mercato si chiude appena finisce: le coppie Up + Down pagano subito.
     *  Ogni 10 s chiede a Polymarket chi ha vinto, per le quote senza coppia. */
    async regolaMercatiChiusi() {
      const t = adesso();
      const segno = (x) => `${x >= 0 ? "+" : ""}${x.toFixed(2)}`;
      for (const r of this.sim.chiudiFiniti(t)) {
        const testo = r.scoperte > 0
          ? `${r.coppie.toFixed(2)} coppie incassate subito (${r.incassato.toFixed(2)} $), ${r.scoperte.toFixed(2)} quote`
            + ` ${r.lato_scoperto === "up" ? "Up" : "Down"} senza coppia: aspetto chi ha vinto`
          : `${r.coppie.toFixed(2)} coppie Up + Down, pagano 1 $ l'una comunque vada: speso ${r.speso.toFixed(2)} $,`
            + ` incassato ${r.incassato.toFixed(2)} $, risultato ${segno(r.risultato)} $`;
        this.avvisa(`[${ora()}] Mercato finito: ${testo}`);
      }
      if (t - this.ultimaRegolazione < 10) return;
      this.ultimaRegolazione = t;
      for (const slug of this.sim.daControllare(t)) {
        let vincitore = null;
        try { vincitore = await esitoMercato(slug); } catch { continue; }
        if (!vincitore) continue;
        const r = this.sim.regola(slug, vincitore);
        if (r) {
          this.avvisa(`[${ora()}] Ha vinto ${vincitore === "up" ? "Up" : "Down"}: pagate le quote senza coppia.`
                      + ` Mercato chiuso: speso ${r.speso.toFixed(2)} $, incassato ${r.incassato.toFixed(2)} $,`
                      + ` risultato ${segno(r.risultato)} $`);
        }
      }
    }

    async azzeraPortafoglio() {
      await this.sim.azzera();
      this.avvisa(`[${ora()}] Portafoglio virtuale ripartito da ${this.sim.p.capitale_eur} € (${this.sim.p.capitale_usd.toFixed(2)} $).`);
    }

    istantanea(minuti) {
      const limite = adesso() - minuti * 60;
      return {
        ora: adesso(), asset: this.oss.asset, durata: this.oss.durata,
        ultimo: this.ultimo, ultimo_ok: this.ultimoOk, motivo: this.oss.motivo, errore: this.errore,
        storico: this.storico.filter((p) => p[0] >= limite),
        riepilogo: this.oss.riepilogo(),
        log: this.log.slice(-12),
        sim: this.sim.istantanea(),
      };
    }
  }

  /* ---------------------------------------------------------------- avvio */
  let stato = null;
  let sveglia = null;            // per ripartire subito quando la pagina torna visibile

  async function sincronizzaOrologio() {
    try {
      const t = Number(await httpJson(`${CLOB}/time`));
      if (Number.isFinite(t) && t > 1e9) {
        const s = t - Date.now() / 1000;
        scarto = Math.abs(s) > 1.5 ? s : 0;
      }
    } catch { /* si usa l'ora del telefono */ }
  }

  async function ciclo() {
    for (;;) {
      const t0 = performance.now();
      await stato.unControllo();
      await stato.regolaMercatiChiusi();
      let attesa = 1000 - (performance.now() - t0);
      if (stato.errore) attesa = Math.max(attesa, 2000);
      await new Promise((r) => { sveglia = r; setTimeout(r, Math.max(0, attesa)); });
      sveglia = null;
    }
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && sveglia) sveglia();
  });

  /** Fa partire i controlli. Una sola scheda alla volta fa girare il bot (le altre aspettano):
   *  il portafoglio si legge solo dopo, cosi' e' quello aggiornato dall'altra scheda. */
  let inAttesa = false;
  function avvia() {
    const parti = async () => {
      inAttesa = false;
      await sincronizzaOrologio();
      const s = new Stato();
      await s.sim.prepara();
      s.avvisa(`[${ora()}] Bot avviato in questa pagina: lavora finché resta aperta.`);
      stato = s;
      ciclo();
    };
    if (navigator.locks?.request) {
      let preso = false;
      setTimeout(() => { if (!preso) inAttesa = true; }, 300);
      navigator.locks.request("monitor-updown-bot", () => {
        preso = true;
        parti();
        return new Promise(() => {});        // tiene il blocco finché la pagina resta aperta
      });
    } else {
      parti();
    }
  }

  return {
    avvia, validaRegole, REGOLE_BASE, LIMITI, ASSET, DURATE,
    get stato() { return stato; },
    get inAttesa() { return inAttesa; },
    adesso,
    _test: { commissione, coppieConvenienti, Simulatore, valorePosizione, riassuntoChiusi },
  };
})();
