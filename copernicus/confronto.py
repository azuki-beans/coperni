"""Confronto fra le previsioni CAMS pubblicate e le misure delle centraline APPA Trento.

Strumento di verifica da lanciare a mano (`manage.py confronto_appa`): il sito non lo usa.
Open data APPA (CC BY 4.0): https://bollettino.appa.tn.it/aria/scarica

Da ricordare leggendo i risultati: una cella CAMS (0.1°, circa 8×11 km) media fondovalle e
montagna, una centralina misura un punto; CAMS qui è una previsione (prime 24 ore di ogni corsa).
"""

import csv
import io
import statistics
import urllib.request
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple

from copernicus import griglia

URL_APPA = 'https://bollettino.appa.tn.it/aria/opendata/csv/{dal},{al}/'
GIORNI_MAX = 90  # limite di APPA per richiesta
ORE_MIN_GIORNO = 18  # media giornaliera solo con almeno il 75% delle ore
# APPA numera le ore 1..24 senza dichiarare il fuso. Assunzione: ora solare (UTC+1) e ora = fine
# dell'intervallo, quindi l'ora h corrisponde all'istante UTC h-1.
SFASAMENTO_DEFAULT = -1

INQUINANTI = {'PM10': 'pm10', 'PM2.5': 'pm2p5', 'Biossido di Azoto': 'no2', 'Ozono': 'o3',
              'Biossido Zolfo': 'so2'}  # nome APPA -> codice; il CO non è fra i dati di Coperni


class Stazione(NamedTuple):
    lat: float
    lon: float
    tipo: str
    esatta: bool  # True: posizione della centralina in OpenStreetMap; False: via o zona


# APPA non pubblica le coordinate. Tipi dal "Rapporto qualità dell'aria 2023", tabella 4.1
# (l'A22 non fa parte del programma di valutazione).
STAZIONI = {
    'Parco S. Chiara': Stazione(46.0629, 11.1262, 'urbana, fondo', True),
    'Via Bolzano': Stazione(46.1043, 11.1102, 'urbana, traffico', True),
    'Monte Gaza': Stazione(46.0825, 10.9581, 'rurale, in quota', True),
    'Rovereto': Stazione(45.8913, 11.0411, 'urbana, fondo', False),
    'Borgo Valsugana': Stazione(46.0519, 11.4536, 'suburbana, fondo', False),
    'Riva del Garda': Stazione(45.8930, 10.8450, 'suburbana, fondo', False),
    'Piana Rotaliana': Stazione(46.1970, 11.1130, 'rurale, fondo', False),
    'A22 (Avio)': Stazione(45.7420, 10.9720, 'autostrada', False),
}


class Coppia(NamedTuple):
    stazione: str
    inquinante: str
    giorno: date  # giorno APPA
    ora: int  # 1..24
    istante: datetime  # UTC
    misurato: float
    cams: float


def scarica_appa(dal: date, al: date) -> str:
    richiesta = urllib.request.Request(URL_APPA.format(dal=dal, al=al), headers={'User-Agent': 'python'})
    with urllib.request.urlopen(richiesta, timeout=60) as risposta:
        return risposta.read().decode('latin-1')


def leggi_appa(testo: str) -> dict[tuple[str, str, date, int], float]:
    """(stazione, inquinante, giorno, ora) -> µg/m³. Una stazione sconosciuta è un errore: meglio
    accorgersene che escluderla in silenzio."""
    misure = {}
    for riga in csv.DictReader(io.StringIO(testo)):
        if (inquinante := INQUINANTI.get(riga['Inquinante'])) is None:
            continue
        if riga['Stazione'] not in STAZIONI:
            raise ValueError(f"stazione APPA senza coordinate in STAZIONI: {riga['Stazione']!r}")
        try:
            valore = float(riga['Valore'])
        except ValueError:  # dato mancante
            continue
        misure[riga['Stazione'], inquinante, date.fromisoformat(riga['Data']), int(riga['Ora'])] = valore
    return misure


def leggi_cams(giorni: list[str]) -> dict[tuple[int, int, str, datetime], float]:
    """(lat, lon, inquinante, istante UTC) -> µg/m³ per le celle delle stazioni, dalle prime 24 ore
    di ogni corsa come nello storico dei grafici."""
    celle = {cella(s) for s in STAZIONI.values()}
    lat, lon = zip(*celle)
    codici = list(INQUINANTI.values())
    colonne = ', '.join(f'"{c}"' for c in codici)
    righe = griglia._cursore().execute(
        f'''SELECT regexp_extract(filename, '(\\d{{4}}-\\d{{2}}-\\d{{2}})\\.parquet$', 1), ora, lat, lon, {colonne}
            FROM read_parquet(?, filename = true)
            WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? AND ora < ?''',
        [[griglia._file(g) for g in giorni], min(lat), max(lat), min(lon), max(lon), griglia.ORE_STORICO],
    ).fetchall()
    return {
        (la, lo, codice, griglia._inizio_corsa(giorno) + timedelta(hours=ora)): v / griglia.SCALA_VALORE
        for giorno, ora, la, lo, *valori in righe if (la, lo) in celle
        for codice, v in zip(codici, valori) if v is not None
    }


def cella(stazione: Stazione) -> tuple[int, int]:
    return griglia._cella(stazione.lat), griglia._cella(stazione.lon)


def accoppia(misure: dict, cams: dict, sfasamento: int = SFASAMENTO_DEFAULT) -> list[Coppia]:
    coppie = []
    for (nome, inquinante, giorno, ora), misurato in misure.items():
        istante = datetime.combine(giorno, datetime.min.time(), tzinfo=UTC) + timedelta(hours=ora + sfasamento)
        previsto = cams.get((*cella(STAZIONI[nome]), inquinante, istante))
        if previsto is not None:
            coppie.append(Coppia(nome, inquinante, giorno, ora, istante, misurato, previsto))
    return coppie


def _indicatori(valori: list[tuple[float, float]]) -> dict:
    """Scarto = CAMS - misurato: positivo se CAMS sovrastima."""
    misurati, previsti = zip(*valori)
    try:
        correlazione = statistics.correlation(misurati, previsti)
    except statistics.StatisticsError:  # meno di due valori, o serie costante
        correlazione = None
    return {
        'n': len(valori),
        'misurato': statistics.fmean(misurati),
        'cams': statistics.fmean(previsti),
        'scarto': statistics.fmean(p - m for m, p in valori),
        'errore': statistics.fmean(abs(p - m) for m, p in valori),
        'correlazione': correlazione,
    }


def riepilogo(coppie: list[Coppia]) -> list[dict]:
    """Per stazione e inquinante, indicatori sui valori orari e sulle medie giornaliere (`giorni`,
    None se nessun giorno ha abbastanza ore)."""
    gruppi = defaultdict(list)
    for c in coppie:
        gruppi[c.stazione, c.inquinante].append(c)
    righe = []
    for nome in STAZIONI:
        for inquinante in INQUINANTI.values():
            if not (gruppo := gruppi.get((nome, inquinante))):
                continue
            per_giorno = defaultdict(list)
            for c in gruppo:
                per_giorno[c.giorno].append((c.misurato, c.cams))
            medie = [tuple(map(statistics.fmean, zip(*v))) for v in per_giorno.values() if len(v) >= ORE_MIN_GIORNO]
            righe.append({
                'stazione': nome, 'inquinante': inquinante,
                'ore': _indicatori([(c.misurato, c.cams) for c in gruppo]),
                'giorni': _indicatori(medie) if medie else None,
            })
    return righe
