"""Metadati del sito per motori di ricerca e condivisione: anteprime dei link (Open Graph),
favicon, robots.txt, sitemap con le due lingue e i luoghi più popolosi, statistiche Cloudflare Web Analytics.
"""

import json
from datetime import date
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.sitemaps import Sitemap
from django.http import HttpResponse
from django.urls import reverse
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET

from copernicus import griglia
from luoghi.models import Citta, Comune

URL_REPO = 'https://github.com/azuki-beans/coperni'

# Immagine per le anteprime dei link (1200×630), servita da GitHub come in p7m-apri
IMMAGINE_ANTEPRIMA = 'https://raw.githubusercontent.com/azuki-beans/coperni/main/docs/og-image.png'

# la "C" del logo nell'header, come SVG: niente file statici da servire
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="8" fill="#6c8cff"/>'
    '<text x="16" y="21.5" font-family="system-ui,sans-serif" font-size="15" font-weight="700" '
    'fill="#fff" text-anchor="middle">C</text></svg>'
)

# nella sitemap (mappe con il nome del luogo nel titolo) e nella classifica: i luoghi più cercati
POPOLAZIONE_MIN_COMUNI = 50_000
POPOLAZIONE_MIN_CITTA = 500_000

# stato della mappa nell'URL (link condivisi): non cambia la pagina, fuori dall'URL canonico
PARAMETRI_VISTA = ('inquinante', 'lato', 'istante')

# pagine che non dipendono dal centro: il canonico è senza query string. Prima il menu portava
# il centro anche sulla classifica e Google ne vedeva centinaia di copie ("duplicate")
PAGINE_SENZA_CENTRO = {'classifica', 'incorpora'}


def _url_canonico(request) -> str:
    match = request.resolver_match
    if match and match.url_name in PAGINE_SENZA_CENTRO:
        return request.build_absolute_uri(request.path)
    query = urlencode([(k, v) for k, v in request.GET.items() if k not in PARAMETRI_VISTA])
    return request.build_absolute_uri(request.path + (f'?{query}' if query else ''))


def _json_ld(request) -> str:
    """Dati strutturati schema.org (WebSite), già pronti per <script type="application/ld+json">."""
    dati = {
        '@context': 'https://schema.org',
        '@type': 'WebSite',
        'name': 'Coperni',
        'url': request.build_absolute_uri(reverse('places:map')),
        'inLanguage': get_language(),
        'description': _('Air quality forecasts from Copernicus on a map, for every town in Italy '
                         'and every city in Europe: now and for the next 48 hours.'),
        # stesso @id dell'organizzazione nel JSON-LD dell'hub azukibeans.dev: un'unica entità
        'publisher': {
            '@type': 'Organization',
            '@id': 'https://azukibeans.dev/#org',
            'name': 'azuki-beans',
            'url': 'https://azukibeans.dev/',
        },
    }
    # "<" escapato: il testo non può chiudere il tag <script>
    return json.dumps(dati, ensure_ascii=False).replace('<', '\\u003c')


def sito(request):
    """Context processor: URL canonico, repository, immagine di anteprima, favicon e statistiche (se configurate)."""
    return {
        'url_canonico': _url_canonico(request),
        'url_repo': URL_REPO,
        'immagine_anteprima': IMMAGINE_ANTEPRIMA,
        'favicon_svg': FAVICON_SVG,
        'cf_analytics_token': settings.CLOUDFLARE_ANALYTICS_TOKEN,
        'json_ld': _json_ld(request),
    }


@require_GET
@cache_control(public=True, max_age=7 * 24 * 3600)
def favicon(request):
    return HttpResponse(FAVICON_SVG, content_type='image/svg+xml')


@require_GET
@cache_control(public=True, max_age=24 * 3600)
def robots(request):
    sitemap = request.build_absolute_uri(reverse('django.contrib.sitemaps.views.sitemap'))
    righe = [
        'User-agent: *',
        # API JSON e cambio lingua (solo redirect): niente da indicizzare. Le API restano però
        # scansionabili: Google esegue il JS di mappa e grafici e, se la fetch è bloccata, vede
        # pagine vuote ("Soft 404"); fuori dall'indice le tiene l'header X-Robots-Tag
        'Allow: /copernicus/api/',
        'Disallow: /copernicus/',
        'Disallow: /lingua/',
        'Disallow: /luoghi/',
        '',
        f'Sitemap: {sitemap}',
    ]
    return HttpResponse('\n'.join(righe) + '\n', content_type='text/plain')


def _ultima_corsa() -> date | None:
    """Giorno dell'ultima corsa CAMS: le mappe e la classifica cambiano con lei."""
    try:
        giorni = griglia.indice()['giorni']
    except Exception:
        return None
    return date.fromisoformat(giorni[-1]) if giorni else None


class SitemapBase(Sitemap):
    """Voci in tutte le lingue, con <xhtml:link hreflang> e x-default (inglese)."""

    i18n = True
    alternates = True
    x_default = True
    protocol = 'https'

    def get_urls(self, *args, **kwargs):
        # una lettura dell'indice per sitemap, non una per voce
        self._corsa = _ultima_corsa()
        return super().get_urls(*args, **kwargs)


class SitemapPagine(SitemapBase):
    changefreq = 'hourly'

    def items(self):
        from pagine.views import PAGINE

        # niente grafici: sono noindex (solo JS, Google li segnalava come "Soft 404")
        return ['places:map', 'places:classifica', 'places:incorpora', *(f'pagine:{slug}' for slug in PAGINE)]

    def location(self, item):
        if item.startswith('pagine:'):
            return reverse('pagine:pagina', args=[item.removeprefix('pagine:')])
        return reverse(item)

    def priority(self, item):
        return 1.0 if item == 'places:map' else 0.5

    def lastmod(self, item):
        # le pagine di documentazione non cambiano con i dati: niente data
        return None if item.startswith('pagine:') or item == 'places:incorpora' else self._corsa


class SitemapLuoghi(SitemapBase):
    changefreq = 'hourly'
    priority = 0.7

    def items(self):
        comuni = Comune.objects.filter(popolazione__gte=POPOLAZIONE_MIN_COMUNI).order_by('-popolazione')
        citta = Citta.objects.filter(popolazione__gte=POPOLAZIONE_MIN_CITTA).order_by('-popolazione')
        return [f'comune={c.codice}' for c in comuni] + [f'citta={c.geonameid}' for c in citta]

    def location(self, item):
        return f"{reverse('places:map')}?{item}"

    def lastmod(self, item):
        return self._corsa


SITEMAPS = {'pagine': SitemapPagine, 'luoghi': SitemapLuoghi}
