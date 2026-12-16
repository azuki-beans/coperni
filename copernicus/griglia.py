"""Lettura dei Parquet CAMS pubblicati dal job (vedi export.py per il layout).

Il web non scarica mai un file intero: DuckDB legge via HTTP range request solo i row group
che contengono la finestra richiesta attorno al centro. Bucket pubblico in lettura, quindi
basta HTTPS senza credenziali; in sviluppo CAMS_STORAGE può essere una cartella locale.
"""

import json
import math
import threading
import time
import urllib.error
from functools import lru_cache
import urllib.request
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
from django.conf import settings

from copernicus import eaqi

# codice inquinante (usato in env/soglie/Parquet) -> variabile richiesta ad ADS / nome nel NetCDF
POLLUTANT_VARIABLES = {
    'pm2p5': {'cds': 'particulate_matter_2.5um', 'nc': 'pm2p5_conc'},
    'pm10': {'cds': 'particulate_matter_10um', 'nc': 'pm10_conc'},
    'no2': {'cds': 'nitrogen_dioxide', 'nc': 'no2_conc'},
    'o3': {'cds': 'ozone', 'nc': 'o3_conc'},
    'so2': {'cds': 'sulphur_dioxide', 'nc': 'so2_conc'},
}

SCALA_COORD = 100  # lat/lon salvate come gradi x100
SCALA_VALORE = 10  # valori salvati come µg/m³ x10
PASSO = 0.1  # griglia nativa CAMS
PASSO_INT = round(PASSO * SCALA_COORD)
# centri cella CAMS a x.x5° (es. 30.05, 11.15): in unità x100 sono i multipli di 10 + 5
OFFSET_CENTRO = PASSO_INT // 2
UNITA = 'µg/m³'

LATO_CELLE = (10, 20, 50, 100)  # celle sul lato lungo della viewport (scelte in UI)
LATO_DEFAULT = 20  # area iniziale della mappa
# Classifica: area proporzionata alla città invece della finestra dei grafici (~150 km), in cui
# montagne e campagne attorno addolcivano la media (es. Trento). Stima semplificata: l'area urbana
# è un quadrato di lato √(abitanti / DENSITA_URBANA) km, arrotondato a un numero dispari di celle.
DENSITA_URBANA = 4000  # abitanti per km², ordine di grandezza di un'area urbana europea
KM_GRADO = 111.32
# "max": tutto il dominio CAMS, in blocchi di BLOCCO×BLOCCO celle (0.5°): ~11.700 valori invece di
# 294.000, che il browser non riuscirebbe a disegnare. Uguale per tutti (non dipende dal centro).
LATO_MAX = 'max'
BLOCCO = 5
# bordi esterni del dominio CAMS Europa (centri cella da 30.05 a 71.95, da -24.95 a 44.95)
DOMINIO = [[30.0, -25.0], [72.0, 45.0]]
# inquadratura dell'area "max": dalla Sicilia a Stoccolma, dal Portogallo alla Finlandia. Tutto il
# dominio (Canarie–Capo Nord) in "contain" lasciava una fascia di dati stretta tra bande vuote; i
# blocchi restano comunque su tutto il dominio e si vedono trascinando la mappa.
INQUADRATURA_MAX = [[36.5, -10.0], [59.5, 30.0]]
ORE_STORICO = 24  # di ogni corsa passata si usano solo le prime 24h (le successive le copre la corsa dopo)
SERIE_GIORNI_INDIETRO = 7
INDICE_TTL = 300  # secondi: il job aggiorna l'indice una volta al giorno


def url_base() -> str:
    base = settings.CAMS_STORAGE.rstrip('/')
    if base.startswith('gs://'):
        return 'https://storage.googleapis.com/' + base.removeprefix('gs://')
    return base


_json = {}  # nome file -> (valore, letto_il)
_locale = threading.local()
_connessione = None
_lock = threading.Lock()


def _leggi_json(nome: str, assente=None):
    """File JSON piccolo scritto dal job, tenuto in memoria per INDICE_TTL secondi."""
    valore, letto_il = _json.get(nome, (None, 0.0))
    if valore is None or time.monotonic() - letto_il > INDICE_TTL:
        url = f'{url_base()}/{nome}'
        try:
            if url.startswith('https://'):
                with urllib.request.urlopen(url, timeout=10) as risposta:
                    valore = json.load(risposta)
            else:
                valore = json.loads(Path(url).read_text())
        except FileNotFoundError, urllib.error.HTTPError:
            if assente is None:
                raise
            valore = assente
        _json[nome] = (valore, time.monotonic())
    return valore


def indice() -> dict:
    """{'giorni': [...iso...], 'ore': 49} — quali corse esistono (su HTTP il bucket non si lista)."""
    return _leggi_json('indice.json')


def classifica() -> dict:
    """Media del giorno per luogo sull'ultima corsa (vedi export.classifica); {} se il job non
    l'ha ancora prodotta."""
    return _leggi_json('classifica.json', assente={})


def _cursore():
    """Un cursore per thread sulla stessa connessione DuckDB: le cache di metadati Parquet/HTTP
    stanno nel database e sono condivise da tutti i thread, e restano finché l'istanza Cloud Run
    è calda (i file di una corsa sono immutabili)."""
    global _connessione
    if getattr(_locale, 'cursore', None) is None:
        with _lock:
            if _connessione is None:
                _connessione = duckdb.connect()
                _connessione.execute('SET enable_http_metadata_cache = true')
                _connessione.execute('SET enable_object_cache = true')
            _locale.cursore = _connessione.cursor()
    return _locale.cursore


def _file(giorno: str) -> str:
    return f'{url_base()}/{giorno}.parquet'


def _cella(valore: float) -> int:
    """Coordinata in gradi -> centro della cella CAMS che la contiene, in unità x100."""
    return round((valore * SCALA_COORD - OFFSET_CENTRO) / PASSO_INT) * PASSO_INT + OFFSET_CENTRO


def lato_classifica(lat: float, popolazione: int) -> int:
    """Celle sul lato est-ovest dell'area di un luogo in classifica (1, 3, 5…, centrata sulla
    cella del luogo; `finestra(..., aspect=1)` ne ricava il lato nord-sud). Es. Trento 1,
    Milano e Roma 3, Londra 7."""
    lato_km = math.sqrt(max(popolazione, 0) / DENSITA_URBANA)
    celle = lato_km / (PASSO * KM_GRADO * math.cos(math.radians(lat)))
    return 2 * math.floor(celle / 2) + 1


def finestra(lat: float, lon: float, lato: int, aspect: float) -> dict:
    """Finestra di celle attorno al centro con `lato` celle sul lato lungo della viewport.

    In Web Mercator una cella di 0.1° a latitudine φ appare 1/cos φ volte più alta che larga:
    per riempire una viewport larga/alta = aspect, l'altro lato è lato·cosφ/aspect (se la
    viewport è orizzontale) o lato·aspect/cosφ (se è verticale), arrotondato per eccesso.
    """
    aspect = min(max(aspect, 0.25), 4.0)
    cos_lat = math.cos(math.radians(lat))
    if aspect >= 1:
        nx, ny = lato, math.ceil(lato * cos_lat / aspect)
    else:
        nx, ny = math.ceil(lato * aspect / cos_lat), lato
    lat_c, lon_c = _cella(lat), _cella(lon)
    lat_min = lat_c - (ny - 1) // 2 * PASSO_INT
    lon_min = lon_c - (nx - 1) // 2 * PASSO_INT
    return {
        'nx': nx, 'ny': ny,
        'lat_min': lat_min, 'lat_max': lat_min + (ny - 1) * PASSO_INT,
        'lon_min': lon_min, 'lon_max': lon_min + (nx - 1) * PASSO_INT,
    }


def _limiti(f: dict) -> list[list[float]]:
    """Bordi esterni della finestra in gradi [[sud, ovest], [nord, est]], per inquadrare la mappa."""
    mezzo = PASSO / 2
    return [
        [round(f['lat_min'] / SCALA_COORD - mezzo, 2), round(f['lon_min'] / SCALA_COORD - mezzo, 2)],
        [round(f['lat_max'] / SCALA_COORD + mezzo, 2), round(f['lon_max'] / SCALA_COORD + mezzo, 2)],
    ]


def _inizio_corsa(giorno: str) -> datetime:
    return datetime.combine(date.fromisoformat(giorno), datetime.min.time(), tzinfo=UTC)


def _corsa_per(istante: datetime, giorni: list[str], ore: int) -> tuple[str, int] | None:
    """La corsa più recente che copre l'istante (la più fresca è la previsione migliore) e
    l'offset in ore dal suo inizio. None se l'istante cade in un buco tra corse."""
    for giorno in reversed(giorni):
        ora = (istante - _inizio_corsa(giorno)) // timedelta(hours=1)
        if 0 <= ora < ore:
            return giorno, ora
    return None


def celle(lat: float, lon: float, inquinante: str, lato: int, aspect: float,
          istante: datetime | None = None) -> dict:
    """Valori della finestra per un'ora (default: quella corrente), dalla corsa più recente che
    la copre. L'ora viene ricondotta all'intervallo disponibile: dall'inizio della corsa più
    vecchia nell'indice all'ultima ora della più recente."""
    if inquinante not in POLLUTANT_VARIABLES:  # finisce in SQL come nome di colonna
        raise ValueError(f'inquinante sconosciuto: {inquinante!r}')
    f = finestra(lat, lon, lato, aspect)
    giorni, ore = indice()['giorni'], indice()['ore']
    risultato = {'limiti': _limiti(f), 'nx': f['nx'], 'ny': f['ny'], 'passo': PASSO, 'unita': UNITA,
                 'timestamp': None, 'corsa': None, 'primo': None, 'ultimo': None, 'celle': [],
                 'eaqi': None}
    if not giorni:
        return risultato

    primo = _inizio_corsa(giorni[0])
    ultimo = _inizio_corsa(giorni[-1]) + timedelta(hours=ore - 1)
    istante = (istante or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0)
    istante = min(max(istante, primo), ultimo)
    risultato |= {'timestamp': istante.isoformat(), 'primo': primo.isoformat(), 'ultimo': ultimo.isoformat()}

    trovata = _corsa_per(istante, giorni, ore)
    if trovata is None:
        return risultato
    giorno, ora = trovata
    righe = _cursore().execute(
        f'''SELECT lat, lon, "{inquinante}" FROM read_parquet(?)
            WHERE ora = ? AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND "{inquinante}" IS NOT NULL''',
        [_file(giorno), ora, f['lat_min'], f['lat_max'], f['lon_min'], f['lon_max']],
    ).fetchall()
    risultato['corsa'] = _inizio_corsa(giorno).isoformat()  # emissione della previsione (00 UTC)
    risultato['celle'] = [
        [la / SCALA_COORD, lo / SCALA_COORD, v / SCALA_VALORE] for la, lo, v in righe
    ]
    risultato['eaqi'] = _eaqi_finestra(f, giorno, ora)
    return risultato


def panoramica(inquinante: str, istante: datetime | None = None) -> dict:
    """Come celle(), ma su tutto il dominio: media di ogni blocco di BLOCCO×BLOCCO celle.
    Niente indice EEA: una media su tutta l'Europa non direbbe niente."""
    if inquinante not in POLLUTANT_VARIABLES:
        raise ValueError(f'inquinante sconosciuto: {inquinante!r}')
    giorni, ore = indice()['giorni'], indice()['ore']
    risultato = {'limiti': INQUADRATURA_MAX, 'passo': round(PASSO * BLOCCO, 2), 'unita': UNITA,
                 'timestamp': None, 'corsa': None, 'primo': None, 'ultimo': None, 'celle': [],
                 'eaqi': None}
    if not giorni:
        return risultato

    primo = _inizio_corsa(giorni[0])
    ultimo = _inizio_corsa(giorni[-1]) + timedelta(hours=ore - 1)
    istante = (istante or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0)
    istante = min(max(istante, primo), ultimo)
    risultato |= {'timestamp': istante.isoformat(), 'primo': primo.isoformat(), 'ultimo': ultimo.isoformat()}

    if (trovata := _corsa_per(istante, giorni, ore)) is None:
        return risultato
    giorno, ora = trovata
    risultato['corsa'] = _inizio_corsa(giorno).isoformat()
    risultato['celle'] = _blocchi(giorno, ora, inquinante)
    return risultato


@lru_cache(maxsize=32)
def _blocchi(giorno: str, ora: int, inquinante: str) -> list[list[float]]:
    """Medie a blocchi di un'ora: legge tutta la colonna dell'inquinante (~11 MB), quindi si tiene
    in memoria. I file di una corsa non cambiano; 32 voci ≈ 60 MB."""
    lato = PASSO_INT * BLOCCO
    # floor e non //: in DuckDB la divisione intera tronca verso zero (longitudini negative)
    righe = _cursore().execute(
        f'''SELECT floor(lat / {lato}) AS i, floor(lon / {lato}) AS j, avg("{inquinante}")
            FROM read_parquet(?) WHERE ora = ? AND "{inquinante}" IS NOT NULL GROUP BY ALL''',
        [_file(giorno), ora],
    ).fetchall()
    centro = lato / 2
    return [
        [(i * lato + centro) / SCALA_COORD, (j * lato + centro) / SCALA_COORD, round(v / SCALA_VALORE, 1)]
        for i, j, v in righe
    ]


def _eaqi_finestra(f: dict, giorno: str, ora: int) -> int | None:
    """Livello EEA (1..6) dell'ora sulla media della finestra di ogni inquinante: lo stesso numero che
    serie() dà ai grafici per quell'ora e quella corsa. Stessi row group della query delle celle."""
    inquinanti = settings.COPERNICUS_POLLUTANTS
    medie = ', '.join(f'avg("{c}")' for c in inquinanti)
    valori = _cursore().execute(
        f'''SELECT {medie} FROM read_parquet(?)
            WHERE ora = ? AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?''',
        [_file(giorno), ora, f['lat_min'], f['lat_max'], f['lon_min'], f['lon_max']],
    ).fetchone()
    return eaqi.livello({c: v / SCALA_VALORE for c, v in zip(inquinanti, valori) if v is not None})


def serie(lat: float, lon: float, lato: int, aspect: float) -> dict:
    """Media oraria della finestra per ogni inquinante: storico dalle prime 24h delle corse degli
    ultimi SERIE_GIORNI_INDIETRO giorni + tutta l'ultima corsa (previsione fino a +48h). In più
    l'indice EEA di ogni ora (`eaqi`), calcolato su quelle medie."""
    f = finestra(lat, lon, lato, aspect)
    giorni = indice()['giorni']
    if not giorni:
        return {'limiti': _limiti(f), 'serie': {}, 'eaqi': []}

    ultimo = giorni[-1]
    da = date.fromisoformat(ultimo) - timedelta(days=SERIE_GIORNI_INDIETRO)
    scelti = [g for g in giorni if date.fromisoformat(g) >= da]
    inquinanti = settings.COPERNICUS_POLLUTANTS
    medie = ', '.join(f'avg("{c}") AS "{c}"' for c in inquinanti)
    righe = _cursore().execute(
        f'''SELECT regexp_extract(filename, '(\\d{{4}}-\\d{{2}}-\\d{{2}})\\.parquet$', 1) AS giorno, ora, {medie}
            FROM read_parquet(?, filename = true)
            WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?
              AND (ora < ? OR filename = ?)
            GROUP BY ALL ORDER BY giorno, ora''',
        [[_file(g) for g in scelti], f['lat_min'], f['lat_max'], f['lon_min'], f['lon_max'],
         ORE_STORICO, _file(ultimo)],
    ).fetchall()

    serie = {
        c: {'unita': UNITA, 'soglia': settings.COPERNICUS_SOGLIE_ALLARME.get(c), 'punti': []}
        for c in inquinanti
    }
    indice_eaqi = []  # livello EEA di ogni ora, dalle medie orarie della finestra
    for giorno, ora, *valori in righe:
        t = (_inizio_corsa(giorno) + timedelta(hours=ora)).isoformat()
        medie = {c: v / SCALA_VALORE for c, v in zip(inquinanti, valori) if v is not None}
        for codice, valore in medie.items():
            serie[codice]['punti'].append({'t': t, 'v': round(valore, 2)})
        if (livello := eaqi.livello(medie)) is not None:
            indice_eaqi.append({'t': t, 'v': livello})
    return {'limiti': _limiti(f), 'serie': {c: s for c, s in serie.items() if s['punti']}, 'eaqi': indice_eaqi}
