"""База розшуку для застосунку «Моє авто»: відкриті дані Нацполіції → підписані файли груп за VIN.

Джерело: data.gov.ua, Національна поліція України, «Інформація про транспортні засоби, що перебувають у
розшуку у зв'язку з їх незаконним заволодінням» (CarsWanted.json). Ліцензія CC BY — з посиланням на джерело.

Що беремо: VIN (номер кузова або шасі, якщо це правильний 17-значний VIN), марка, модель, дата незаконного
заволодіння. НЕ беремо: номерні знаки, номер двигуна, підрозділ поліції, внутрішні ідентифікатори.

Вихід: OUT/wanted/v1/<група>.txt — 1-й рядок: підпис Ed25519 (hex) решти файлу, далі JSON; група — перші
3 символи SHA-256(VIN), як і в довіднику МВС. Порожні групи теж публікуємо: «не знайдено» має бути
підписаною відповіддю, а не відсутнім файлом. Ключ підпису — MVS_SIGNING_KEY (лише в секретах CI).

Запуск: python3 build_wanted.py OUT [CarsWanted.json]   (без файлу — завантажує з data.gov.ua)
"""

import hashlib
import json
import os
import re
import sys
import urllib.request

from build_index import ALLOWED_SOURCE, CKAN, USER_AGENT, VIN_RE, signer

DATASET = '2cd12755-834b-4c43-9026-fe356ce93af5'  # Нацполіція: транспортні засоби в розшуку
FORMAT_VERSION = 1
MAX_BYTES = 300 * 1024 * 1024  # набір ~36 МБ; більше — щось не так із джерелом


def source():
    """Адреса файлу даних і дата його оновлення з опису набору."""
    req = urllib.request.Request(CKAN + DATASET, headers={'User-Agent': USER_AGENT})
    data = json.load(urllib.request.urlopen(req, timeout=120))['result']
    for res in data['resources']:
        url = res.get('url') or ''
        if url.lower().endswith('.json') and 'schema' not in url.lower():
            if not url.startswith(ALLOWED_SOURCE):
                sys.exit(f'Неочікуване джерело даних: {url}')
            return url, (res.get('last_modified') or data.get('metadata_modified') or '')[:10]
    sys.exit('У наборі розшуку немає файлу даних')


def load(path_or_url):
    if os.path.exists(path_or_url):
        with open(path_or_url, 'rb') as f:
            raw = f.read(MAX_BYTES + 1)
    else:
        req = urllib.request.Request(path_or_url, headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(req, timeout=600) as r:
            raw = r.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        sys.exit('Файл розшуку завеликий')
    return json.loads(raw.decode('utf-8-sig'))


def clean(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def records(items):
    """VIN → [марка, модель, дата заволодіння «YYYY-MM-DD»]; для повторів — найсвіжіша дата."""
    out = {}
    for r in items:
        if not isinstance(r, dict):
            continue
        date = (clean(r.get('illegalseizuredate')) or '')[:10]
        date = date if re.fullmatch(r'\d{4}-\d{2}-\d{2}', date) else None
        row = [clean(r.get('brand')), clean(r.get('model')), date]
        for field in ('bodynumber', 'chassisnumber'):
            vin = re.sub(r'[\s-]', '', (clean(r.get(field)) or '').upper())
            if VIN_RE.fullmatch(vin):
                prev = out.get(vin)
                if prev is None or (date or '') > (prev[2] or ''):
                    out[vin] = row
    return out


def build(out_dir, items, as_of, sign):
    folder = os.path.join(out_dir, 'wanted', 'v1')
    os.makedirs(folder, exist_ok=True)
    groups = {f'{i:03x}': {} for i in range(4096)}
    found = records(items)
    for vin, row in found.items():
        groups[hashlib.sha256(vin.encode('ascii')).hexdigest()[:3]][vin] = row
    for grp, cars in groups.items():
        payload = json.dumps({'v': FORMAT_VERSION, 'asOf': as_of, 'cars': cars},
                             ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode('utf-8')
        with open(os.path.join(folder, f'{grp}.txt'), 'wb') as f:
            f.write(sign(payload).encode('ascii') + b'\n' + payload)
    meta = json.dumps({'v': FORMAT_VERSION, 'asOf': as_of, 'cars': len(found), 'groups': 4096},
                      separators=(',', ':')).encode('utf-8')
    with open(os.path.join(folder, 'meta.txt'), 'wb') as f:
        f.write(sign(meta).encode('ascii') + b'\n' + meta)
    print(f'Розшук: {len(found)} авто з VIN, дані станом на {as_of}', flush=True)


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    out_dir = sys.argv[1]
    sign = signer()
    if len(sys.argv) > 2:
        items, as_of = load(sys.argv[2]), os.environ.get('WANTED_AS_OF', '')
    else:
        url, as_of = source()
        items = load(url)
    if not isinstance(items, list) or len(items) < 1000:
        sys.exit('Дані розшуку мають неочікуваний вигляд — нічого не публікуємо')
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', as_of):
        sys.exit('Невідома дата оновлення даних розшуку')
    build(out_dir, items, as_of, sign)


if __name__ == '__main__':
    main()
