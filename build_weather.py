"""Прогноз погоди для застосунку «Моє авто»: MET Norway → підписані файли областей.

Навіщо: застосунок підказує, коли міняти сезонну гуму, за середньою добовою температурою в обласному центрі.
Телефони до MET Norway не звертаються (так вимагають їхні умови для мобільних застосунків і так краще для
приватності): раз на добу цей робот бере прогноз для 25 точок і публікує по файлу на область.

Джерело: MET Norway (Норвезький метеорологічний інститут), https://api.met.no, Locationforecast 2.0 compact.
Ліцензії даних: CC BY 4.0 і NLOD 2.0 — зі згадкою джерела. Умови: https://docs.api.met.no/doc/TermsOfService
(їх прийняв власник застосунку особисто, як вимагають умови).

Правила MET Norway, які тут виконано (номери — для перевірки, див. docs/decisions.md у застосунку):
  1. User-Agent із назвою, версією й контактною поштою (не загальний, не браузерний, не вигаданий).
  2. Лише HTTPS і GET; без HEAD перед GET; підтримка gzip і переадресацій (лише на api.met.no).
  3. Координати — щонайбільше 4 знаки після коми (у нас 2).
  4. Однакові запити не повторюємо: Київ і Київська область — одна точка; кожну точку — раз на добу
     (дозволено не частіше ніж раз на 3 години для світу) і не раніше часу з Expires.
  5. Повторний запит — з If-Modified-Since = попередній Last-Modified; на 304 лишаємо збережені дані.
  6. Запуск не о XX:00 і з випадковою затримкою (у workflow); запити по черзі з паузою — далеко від 20/с.
  7. 429 або 403 — одразу припиняємо всі запити до наступного запуску; 203 (версія застаріла) — попередження
     в журналі, щоб власник оновив код.
  8. Формат — рекомендований compact JSON; точність і межі значень перевіряємо.
  9. У кожному файлі — джерело, ліцензії й час отримання даних (MET радить показувати час отримання).

Вихід: OUT/weather/v1/<область>.txt — 1-й рядок: підпис Ed25519 (hex) решти файлу, далі JSON:
  {"v":1,"city":"kyiv","fetchedAt":"2026-12-09T03:47:12Z","source":"MET Norway","license":"CC BY 4.0, NLOD 2.0",
   "days":[["2026-12-09",-1.2],["2026-12-10",-3.4],...]}
Службовий стан для кешування (Last-Modified, Expires і останні дані точок) — OUT/weather/state.json.

Запуск: python3 build_weather.py OUT   (OUT — поточна публікація gh-pages; ключ — MVS_SIGNING_KEY)
"""

from __future__ import annotations

import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from zoneinfo import ZoneInfo

FORMAT_VERSION = 1
API = 'https://api.met.no/weatherapi/locationforecast/2.0/compact'
API_HOST = 'api.met.no'
# Правило 1: назва застосунку, версія збирача й контакт (пошта підтримки, не особиста).
USER_AGENT = 'MoeAvto/1.0 moeavto.support@gmail.com'
SOURCE = 'MET Norway'
LICENSE = 'CC BY 4.0, NLOD 2.0'
KYIV = ZoneInfo('Europe/Kyiv')
PAUSE_SECONDS = 2  # правило 6: запити по черзі, без сплесків
TIMEOUT_SECONDS = 30
MAX_BYTES = 2 * 1024 * 1024  # compact для однієї точки ~20–40 КБ
MIN_SAMPLES_PER_DAY = 4  # далі за 2,5 доби прогноз щошість годин — 4 значення на добу
MAX_DAYS = 10

# Обласні центри — ті самі ключі й координати, що в застосунку (src/catalog/onboarding.ts, CITIES).
# Змінили там — змініть і тут.
CITIES = [
    ('vinnytsia', 49.23, 28.47),
    ('dnipro', 48.46, 35.05),
    ('donetsk', 48.02, 37.8),
    ('zhytomyr', 50.25, 28.66),
    ('zaporizhzhia', 47.84, 35.14),
    ('ivano_frankivsk', 48.92, 24.71),
    ('kyiv', 50.45, 30.52),
    ('kyiv_oblast', 50.45, 30.52),
    ('kropyvnytskyi', 48.51, 32.26),
    ('luhansk', 48.57, 39.31),
    ('lutsk', 50.75, 25.34),
    ('lviv', 49.84, 24.03),
    ('mykolaiv', 46.98, 32.0),
    ('odesa', 46.48, 30.73),
    ('poltava', 49.59, 34.55),
    ('rivne', 50.62, 26.25),
    ('sumy', 50.91, 34.8),
    ('ternopil', 49.55, 25.59),
    ('uzhhorod', 48.62, 22.3),
    ('kharkiv', 49.99, 36.23),
    ('kherson', 46.64, 32.62),
    ('khmelnytskyi', 49.42, 26.99),
    ('cherkasy', 49.44, 32.06),
    ('chernivtsi', 48.29, 25.94),
    ('chernihiv', 51.5, 31.29),
    ('crimea', 44.95, 34.1),
]


class Stop(Exception):
    """MET просить зменшити навантаження (429) або не приймає наші запити (403) — більше не питаємо."""


def coord(value: float) -> str:
    # Правило 3: щонайбільше 4 знаки після коми, без зайвих нулів (50.45, 32).
    return f'{round(value, 4):.4f}'.rstrip('0').rstrip('.')


def point_key(lat: float, lon: float) -> str:
    return f'{coord(lat)},{coord(lon)}'


def points() -> dict[str, tuple[float, float]]:
    """Унікальні точки: правило 4 — однакові запити (Київ і Київська область) не повторюємо."""
    out: dict[str, tuple[float, float]] = {}
    for _, lat, lon in CITIES:
        out.setdefault(point_key(lat, lon), (round(lat, 4), round(lon, 4)))
    return out


def http_date(dt: datetime) -> str:
    return format_datetime(dt.astimezone(timezone.utc), usegmt=True)


def parse_http_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Правило 2: переадресації підтримуємо, але лише HTTPS на api.met.no."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlparse(newurl)
        if u.scheme != 'https' or u.hostname != API_HOST:
            raise urllib.error.HTTPError(newurl, code, 'Переадресація поза api.met.no', headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_SameHostRedirect)


def fetch(lat: float, lon: float, last_modified: str | None, opener=None):
    """Один GET (правило 2). Повертає (статус, тіло JSON або None, заголовки)."""
    query = urllib.parse.urlencode({'lat': coord(lat), 'lon': coord(lon)})
    headers = {'User-Agent': USER_AGENT, 'Accept-Encoding': 'gzip, deflate'}
    if last_modified:
        headers['If-Modified-Since'] = last_modified  # правило 5: саме попередній Last-Modified
    req = urllib.request.Request(f'{API}?{query}', headers=headers, method='GET')
    try:
        with (opener or _opener).open(req, timeout=TIMEOUT_SECONDS) as r:
            raw = r.read(MAX_BYTES + 1)
            status, hdrs = r.status, r.headers
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return 304, None, e.headers
        if e.code in (403, 429):
            raise Stop(f'HTTP {e.code}') from e
        return e.code, None, e.headers
    if len(raw) > MAX_BYTES:
        return 0, None, hdrs
    if (hdrs.get('Content-Encoding') or '').lower() == 'gzip':
        raw = gzip.decompress(raw)
    return status, json.loads(raw.decode('utf-8')), hdrs


def daily_means(data: dict) -> list[list]:
    """Середня добова температура повітря за київським часом; дні з малою кількістю значень пропускаємо."""
    series = (((data or {}).get('properties') or {}).get('timeseries')) or []
    by_day: dict[str, list[float]] = {}
    for item in series:
        try:
            t = datetime.fromisoformat(item['time'].replace('Z', '+00:00'))
            v = item['data']['instant']['details']['air_temperature']
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not -80 < v < 70:
            continue
        by_day.setdefault(t.astimezone(KYIV).date().isoformat(), []).append(float(v))
    days = [[d, round(sum(vs) / len(vs), 1)] for d, vs in sorted(by_day.items())
            if len(vs) >= MIN_SAMPLES_PER_DAY]
    return days[:MAX_DAYS]


def update_points(state: dict, now: datetime, opener=None, sleep=time.sleep, log=print) -> dict:
    """Оновлює стан точок за правилами 4–7. Повертає новий стан; дані, яких не вдалося оновити, лишаються."""
    old = (state or {}).get('points') or {}
    new: dict = {}
    stopped = False
    for i, (key, (lat, lon)) in enumerate(points().items()):
        prev = old.get(key)
        new[key] = prev
        if stopped:
            continue
        expires = parse_http_date((prev or {}).get('expires'))
        if prev and expires and now < expires:
            log(f'{key}: ще дійсне до {prev["expires"]} — не питаємо (правило 4)')
            continue
        if i:
            sleep(PAUSE_SECONDS)
        try:
            status, data, hdrs = fetch(lat, lon, (prev or {}).get('lastModified'), opener)
        except Stop as e:
            log(f'::warning::MET Norway: {e} — зупиняємо запити до наступного запуску (правило 7)')
            stopped = True
            continue
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            log(f'::warning::{key}: не вдалося отримати прогноз ({e}) — лишаємо попередній')
            continue
        if status == 203:
            log('::warning::MET Norway: версія Locationforecast позначена застарілою (203) — оновіть збирач')
        if status == 304 and prev:
            prev = dict(prev, expires=hdrs.get('Expires') or prev.get('expires'))
            new[key] = prev
            log(f'{key}: не змінилося (304)')
            continue
        if status not in (200, 203) or data is None:
            log(f'::warning::{key}: HTTP {status} — лишаємо попередній')
            continue
        days = daily_means(data)
        if not days:
            log(f'::warning::{key}: у відповіді немає придатних даних — лишаємо попередній')
            continue
        new[key] = {
            'lastModified': hdrs.get('Last-Modified'),
            'expires': hdrs.get('Expires'),
            'fetchedAt': now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'days': days,
        }
        log(f'{key}: {len(days)} днів')
    return {'v': 1, 'points': {k: v for k, v in new.items() if v}}


def write_files(out_dir: str, state: dict, sign) -> int:
    """Файл на кожну область із даними (правило 9: джерело, ліцензія, час отримання)."""
    folder = os.path.join(out_dir, 'weather', 'v1')
    os.makedirs(folder, exist_ok=True)
    count = 0
    for city, lat, lon in CITIES:
        p = state['points'].get(point_key(lat, lon))
        if not p:
            continue
        payload = json.dumps({'v': FORMAT_VERSION, 'city': city, 'fetchedAt': p['fetchedAt'],
                              'source': SOURCE, 'license': LICENSE, 'days': p['days']},
                             ensure_ascii=False, separators=(',', ':'))
        with open(os.path.join(folder, f'{city}.txt'), 'w', encoding='utf-8') as f:
            f.write(sign(payload.encode('utf-8')) + '\n' + payload)
        count += 1
    return count


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    out_dir = sys.argv[1]
    state_path = os.path.join(out_dir, 'weather', 'state.json')
    try:
        with open(state_path, encoding='utf-8') as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    from build_index import signer
    sign = signer()
    state = update_points(state, datetime.now(timezone.utc))
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    with open(state_path, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, separators=(',', ':'))
    written = write_files(out_dir, state, sign)
    print(f'Файлів погоди: {written} з {len(CITIES)}')
    if written == 0:
        sys.exit('Жодного файлу погоди — перевірте журнал')


if __name__ == '__main__':
    main()
