# NOTES

- Judul entry usulan: **Momentum Rotation with a Cash Brake**
- Repo GitHub usulan: `AridropVip/makefun-solana-bars-sprint`
- Entrypoint: `main.py` (deliverables: main.ts or main.py)
- Deadline: 2026-12-19 07:00 WIB

## Spec ringkas
- Protokol `agent-fun/bars-replay/v1`: NDJSON stdin (hello/batch/done),
  satu reply per batch echo seq. Buy = {side, client_id, symbol,
  notional_quote_units, max_slippage_bps}; sell = {side, client_id,
  symbol, qty, max_slippage_bps}. Order fill di open bar berikutnya.
- Kapital 10.000 USDC, simbol hourly (FARTCOIN, JITOSOL, POPCAT, RAY,
  SOL, WETH, WIF), maks weight 25%/simbol, fee 10 bps + slippage 5 bps,
  guardrail min 8 trades, max drawdown 25%, harus mengalahkan baseline
  buy-and-hold pada window forward 72 jam.
- Strategi: skor momentum multi-horizon (log return 6/12/24 jam berbobot)
  dibagi volatilitas, penalti reversal 1 bar. Pegang maks 4 simbol
  terkuat bertren positif, bobot proporsional skor dibatasi cap 25%,
  target invested 98% saat tren positif; toehold 35% di simbol terkuat
  bila semua sedikit negatif; cash penuh bila semua tren negatif dalam.
- Hysteresis: bonus incumbency untuk posisi yang dipegang, rebalance
  <3% equity dilewati, trim hanya bila overweight >25% dan >4% equity.
- Bar warmup (t < first_close_ms) hanya membangun histori, tanpa order.
  Pengaman guardrail: mulai bar live ke-56, bila trades <8 lakukan
  rotasi kecil nyata di simbol terkuat.
- Deterministik, stdlib saja, tanpa jaringan/secret.

## Validasi (simulasi lokal, draft sendiri)
Perintah: harness NDJSON sintetis ke `python3 main.py`: hello 4 simbol
(SOL +0,4%/jam, WETH +0,1%, WIF +0,8%, POPCAT -0,6%), 30 bar warmup lalu
20 bar live, akun cash penuh.
Hasil persis:
- 50 reply, seq 0..49 urut.
- 30 reply warmup: orders kosong semua.
- Reply live pertama (seq 30): buy WIF, SOL, WETH masing-masing
  `notional_quote_units=2500000000` (cap 25% dari 10.000 USDC); POPCAT
  yang trennya negatif tidak dibeli. `bars simulation OK`.

## Hambatan
- Tidak menjalankan kit CLI/grade-local sesuai batas keamanan tugas;
  performa vs baseline buy-and-hold di dev window belum terukur di sini.
  Jumlah bar warmup persis dan nilai first_close_ms mengikuti hello
  harness saat grading.
