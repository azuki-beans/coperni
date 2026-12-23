import csv
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from copernicus import confronto, griglia


class Command(BaseCommand):
    help = (
        'Confronta le previsioni CAMS su CAMS_STORAGE con le misure orarie delle centraline APPA '
        'Trento (open data): scarto, errore medio e correlazione per stazione e inquinante.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--dal', type=date.fromisoformat, default=None,
                            help='Primo giorno (YYYY-MM-DD). Default: la corsa più vecchia disponibile.')
        parser.add_argument('--al', type=date.fromisoformat, default=None,
                            help='Ultimo giorno (YYYY-MM-DD). Default: ieri.')
        parser.add_argument('--csv', type=Path, default=None,
                            help='Salva qui tutte le coppie orarie misurato/CAMS.')
        parser.add_argument('--sfasamento', type=int, default=confronto.SFASAMENTO_DEFAULT,
                            help="Ore da sommare all'ora APPA (1..24) per avere l'istante UTC. Default: %(default)s "
                                 '(ora solare, fine intervallo).')

    def handle(self, *args, **options):
        disponibili = griglia.indice()['giorni']
        if not disponibili:
            raise CommandError('Nessuna corsa CAMS in CAMS_STORAGE.')
        dal = options['dal'] or date.fromisoformat(disponibili[0])
        al = options['al'] or datetime.now(UTC).date() - timedelta(days=1)
        if dal > al:
            raise CommandError(f'Intervallo vuoto: {dal} è dopo {al}.')
        if (al - dal).days >= confronto.GIORNI_MAX:
            raise CommandError(f'APPA accetta al massimo {confronto.GIORNI_MAX} giorni per richiesta.')
        # un giorno in più per lato: con lo sfasamento le ore estreme possono cadere nella corsa accanto
        giorni = [g for g in disponibili
                  if dal - timedelta(days=1) <= date.fromisoformat(g) <= al + timedelta(days=1)]
        if not giorni:
            raise CommandError(f'Nessuna corsa CAMS fra {dal} e {al} (disponibili {disponibili[0]} – {disponibili[-1]}).')

        misure = confronto.leggi_appa(confronto.scarica_appa(dal, al))
        coppie = confronto.accoppia(misure, confronto.leggi_cams(giorni), options['sfasamento'])
        if not coppie:
            raise CommandError('Nessuna ora in comune fra APPA e CAMS.')

        visti = {c.giorno for c in coppie}
        self.stdout.write(f'Giorni confrontati: {len(visti)} ({min(visti)} – {max(visti)}), {len(coppie)} coppie orarie')
        self.stdout.write('Valori in µg/m³; scarto = CAMS - misurato; r = correlazione\n\n')
        self.stdout.write(f"{'':25}{'valori orari':^43}   {'medie giornaliere':^28}")
        self.stdout.write(f"{'stazione':18}{'inq.':7}{'n':>5}{'misur.':>8}{'CAMS':>8}{'scarto':>8}{'errore':>8}{'r':>6}"
                          f"   {'n':>4}{'scarto':>8}{'errore':>8}{'r':>8}")
        for riga in confronto.riepilogo(coppie):
            o, g = riga['ore'], riga['giorni']
            nome = riga['stazione'] + ('' if confronto.STAZIONI[riga['stazione']].esatta else ' *')
            testo = (f"{nome:18}{riga['inquinante']:7}{o['n']:5}{o['misurato']:8.1f}{o['cams']:8.1f}"
                     f"{o['scarto']:+8.1f}{o['errore']:8.1f}{self._r(o):>6}")
            if g:
                testo += f"   {g['n']:4}{g['scarto']:+8.1f}{g['errore']:8.1f}{self._r(g):>8}"
            self.stdout.write(testo)
        self.stdout.write('\n* posizione della centralina approssimata: la cella CAMS potrebbe essere quella accanto')

        if options['csv']:
            with options['csv'].open('w', newline='') as f:
                scrittore = csv.writer(f)
                scrittore.writerow(confronto.Coppia._fields)
                scrittore.writerows(c._replace(istante=c.istante.isoformat()) for c in coppie)
            self.stdout.write(self.style.SUCCESS(f"Coppie orarie salvate in {options['csv']}"))

    @staticmethod
    def _r(indicatori: dict) -> str:
        r = indicatori['correlazione']
        return '–' if r is None else f'{r:.2f}'
