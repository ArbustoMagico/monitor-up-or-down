# Monitor Up or Down (simulazione)

Pagina web che segue i mercati "Up or Down" di Polymarket (Bitcoin, Ethereum, Solana, XRP,
5 o 15 minuti) e prova con **soldi finti** la strategia "compra Up e Down insieme".

- **Sola lettura:** legge solo i prezzi pubblici di Polymarket (e il cambio USDC/EUR di Kraken).
  Nessun ordine vero, nessun login, nessuna chiave.
- **Portafoglio virtuale da 1.000 €:** salvato nel browser di chi apre la pagina (ogni telefono o
  PC ha il suo).
- **Funziona solo mentre la pagina è aperta:** il bot gira dentro il browser. Se chiudi la pagina o
  spegni lo schermo si ferma; quando torni incassa i mercati finiti nel frattempo.

## Le regole del bot (modificabili nella pagina)

1. Compra il lato (Up o Down) che costa **0,48 $** o meno, fino a **100 $** per mercato.
2. Compra l'altro lato quando la coppia costa al massimo **0,90 $**: da lì incassa 1 $ per coppia
   comunque vada.
3. Se a **90 secondi** dalla fine la coppia non è completa, compra l'altro lato al prezzo che c'è
   (in guadagno o in perdita, ma niente scommessa).
4. Negli ultimi 90 secondi non inizia acquisti nuovi.

Compra ai prezzi in vendita veri e paga le commissioni di Polymarket, ma non ha la concorrenza
degli altri bot: nella realtà i risultati sarebbero peggiori.

Sito non ufficiale, non collegato a Polymarket. Non è un consiglio finanziario.

## File

- `index.html`: la pagina.
- `motore.js`: lettura dei prezzi e simulazione del portafoglio.
