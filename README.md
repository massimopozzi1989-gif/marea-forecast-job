# Marea — job delle previsioni

Due volte al giorno calcola, per ogni cella meteo da 0,1° che contiene almeno
una spiaggia (~750 celle), le prossime 168 ore e le scrive nella tabella
Supabase `forecast_cells`. L'app legge da lì: nessuna API meteo chiamata dai
telefoni e nessun abbonamento.

| Dato | Fonte | Licenza |
| --- | --- | --- |
| Vento, raffiche, temperatura aria, tempo (0–120 h) | DWD ICON-EU, griglia ~7 km | GeoNutzV, citare «Deutscher Wetterdienst» |
| Vento e temperatura (120–168 h) | ECMWF IFS open data, 0,25° | CC BY 4.0 |
| Onde (altezza, periodo), temperatura del mare | Copernicus Marine, Mediterraneo ~4 km | Copernicus Marine, uso commerciale gratuito con attribuzione |

Le ore mancanti dopo 78 h (dati ogni 3–6 ore) vengono interpolate fino a 6
ore; la direzione del vento è interpolata sulle componenti vettoriali.

## Attivazione (una volta)

1. **Tabella**: esegui `50_previsioni_meteo_marine.sql` nel SQL Editor di Supabase.
2. **Copernicus Marine**: registrati gratis su
   <https://data.marine.copernicus.eu/register>.
3. **Repository GitHub** con il contenuto di questa cartella più il file delle
   spiagge incluse nell'app:
   ```bash
   cp ../../Xcode/AppSpiagge/Resources/Assets.xcassets/SupplementalBeaches.dataset/beaches.json supplemental_beaches.json
   ```
   Un repository **pubblico** ha minuti di GitHub Actions illimitati e non
   contiene segreti (la chiave anon è già nell'app). Privato: ~2 minuti a
   esecuzione, 2 esecuzioni al giorno, dentro i 2.000 minuti gratuiti.
4. **Secrets** (Settings → Secrets and variables → Actions):
   `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`
   (Supabase → Project Settings → API, chiave *service_role*: solo qui, mai
   nell'app), `COPERNICUSMARINE_SERVICE_USERNAME`, `COPERNICUSMARINE_SERVICE_PASSWORD`.
5. **Prima esecuzione**: Actions → *Marea forecasts* → *Run workflow*. Nel log
   deve comparire `Uploaded 7xx cells` con le tre fonti.

Il job non pubblica nulla se ha meno di 24 ore di vento (fonte giù): l'app
continua con i dati precedenti finché coprono l'ora corrente, poi usa il
ripiego Open-Meteo se abilitato.

## Prova in locale

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/copernicusmarine login        # una volta, chiede utente e password
SUPABASE_ANON_KEY=... .venv/bin/python marea_forecast_job.py --dry-run out.json
```

`--skip-copernicus` e `--skip-ecmwf` saltano le rispettive fonti;
`--limit-cells N` limita le celle per prove rapide.

## Quando l'app diventa a pagamento

Il piano gratuito di Open-Meteo è solo per uso non commerciale: in
`Xcode/AppSpiagge/App/AppConfig.swift` imposta
`openMeteoFallbackEnabled = false` (oppure inserisci `openMeteoAPIKey`).
