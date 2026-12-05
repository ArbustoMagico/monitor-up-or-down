# Testa o Croce (simulazione)

Pagina web (prima si chiamava "Monitor Up or Down") che segue i mercati "Up or Down" di Polymarket (Bitcoin, Ethereum, Solana, XRP,
5 o 15 minuti) e prova con **soldi finti** la strategia "compra Up e Down insieme".

- **Sola lettura:** legge solo i prezzi pubblici di Polymarket (e il cambio USDC/EUR di Kraken).
  Nessun ordine vero, nessun login, nessuna chiave.
- **Portafoglio virtuale da 1.000 €**, uno solo per tutti.
- **Gira 24 ore su 24** su un server gratuito (Render). La pagina su GitHub mostra quello che fa
  il server: puoi chiuderla, il bot continua.
- **Comandi col PIN:** «Ricomincia», cambio di moneta/durata e regole chiedono un PIN.
  Guardare non lo chiede.
- **Nella pagina:** il mercato in corso a tutto schermo (conto alla rovescia, costo della coppia,
  vinti/persi/in arrivo), il portafoglio, le statistiche (quanti mercati vinti, guadagno medio,
  perdita più grande, guadagno all'ora), una barra per ogni mercato chiuso, i risultati per
  giorno e il rischio spiegato con i numeri veri del bot. Tema chiaro o scuro come il telefono.

## Le regole del bot (modificabili nella pagina)

1. Compra il lato (Up o Down) che costa **0,48 $** o meno, fino a **100 $** per mercato.
2. Compra l'altro lato quando la coppia costa al massimo **0,90 $**: da lì incassa 1 $ per coppia
   comunque vada.
3. **Limite di perdita:** se completare la coppia costerebbe già **1,05 $** o più, compra subito
   l'altro lato. La perdita di un mercato resta piccola (prima arrivava a circa −50 $).
4. Se a **90 secondi** dalla fine la coppia non è completa, compra l'altro lato al prezzo che c'è
   (in guadagno o in perdita, ma niente scommessa).
5. Negli ultimi 90 secondi non inizia acquisti nuovi.

Compra ai prezzi in vendita veri e paga le commissioni di Polymarket, ma non ha la concorrenza
degli altri bot: nella realtà i risultati sarebbero peggiori.

Sito non ufficiale, non collegato a Polymarket. Non è un consiglio finanziario.

## Come è fatto

- `index.html`, `motore.js`: la pagina. Con `?server=no` il bot gira nel browser come prima
  (portafoglio salvato in quel browser, solo mentre la pagina è aperta).
- `server/`: il bot in Python (solo libreria standard) che gira su Render.
  Comando di avvio su Render:

  ```
  python server/interfaccia.py --non-aprire --host 0.0.0.0 --pagina ../index.html --pin-hash-file pin.hash --origine https://arbustomagico.github.io --ripristina-da https://raw.githubusercontent.com/ArbustoMagico/monitor-up-or-down/dati/portafoglio-backup.json
  ```

- Il servizio gratuito di Render si addormenta dopo 15 minuti senza visite e cancella i file
  quando riparte. Per questo:
  - il bot visita se stesso ogni 10 minuti;
  - `.github/workflows/backup.yml` ogni 15 minuti salva il portafoglio nel ramo `dati`
    (e intanto lo tiene sveglio). Se Render riavvia, il bot riparte dall'ultimo backup,
    letto dall'API di GitHub (la copia raw può avere qualche minuto di ritardo).
  - Gli orari automatici di GitHub saltano spesso: per questo ogni backup aspetta 14 minuti
    nell'ambiente `attesa-15-minuti` (Settings → Environments, «Wait timer») e poi fa partire
    il successivo. L'orario resta come riserva se la catena si interrompe.
- `server/pin.hash` contiene solo l'impronta del PIN, non il PIN.
- Render non si aggiorna da solo quando cambia il codice (il repository è collegato come
  pubblico): dopo una modifica serve «Manual Deploy → Deploy latest commit».
