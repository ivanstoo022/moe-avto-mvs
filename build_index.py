"""Довідник МВС для застосунку «Моє авто»: відкриті дані МВС → підписані файли груп за VIN.

Джерело: data.gov.ua, набори МВС «Відомості про транспортні засоби та їх власників» (архіви за роки)
і ГСЦ МВС «Інформація про зареєстровані транспортні засоби» (поточний рік). Ліцензія — відкрита
з обов'язковим посиланням на джерело. VIN у даних — з 2021 року.

Що беремо: VIN, дата й назва реєстраційної дії, марка, модель, рік, колір, кузов, пальне, об'єм,
потужність. НЕ беремо: номерні знаки, код адреси, тип власника (фізособа/юрособа), сервісний центр.

Вихід: OUT/v1/<група>.txt — 1-й рядок: підпис Ed25519 (hex) решти файлу, далі JSON; група — перші 3 символи
SHA-256(VIN). Ключ підпису — змінна середовища MVS_SIGNING_KEY (32 байти, hex), лише в секретах CI.

Запуск: python3 build_index.py OUT [файли .zip/.csv …]   (без файлів — завантажує всі джерела)
"""

import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import urllib.request
import zipfile

CKAN = 'https://data.gov.ua/api/3/action/package_show?id='
ALLOWED_SOURCE = 'https://data.gov.ua/'
DATASETS = [
    '06779371-308f-42d7-895e-5a39833375f0',  # МВС: архіви за роки
    '00a6c5c6-ff57-406c-a6e5-795acbaca5c3',  # ГСЦ МВС: поточний рік
]
USER_AGENT = 'moe-avto-mvs-index/1 (+https://github.com)'
VIN_RE = re.compile(r'^[A-HJ-NPR-Z0-9]{17}$')
FORMAT_VERSION = 1
csv.field_size_limit(10_000_000)


def group_of(vin):
    return hashlib.sha256(vin.encode('utf-8')).hexdigest()[:3]


def norm_date(raw):
    """«12.11.2021», «01.01.24» або «2026-01-01» → «2021-11-12»; інакше None."""
    raw = (raw or '').strip()
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', raw)
    if m:
        return f'{m[1]}-{m[2]}-{m[3]}'
    m = re.match(r'^(\d{2})\.(\d{2})\.(\d{2,4})$', raw)
    if m:
        year = m[3] if len(m[3]) == 4 else f'20{m[3]}'
        return f'{year}-{m[2]}-{m[1]}'
    return None


def to_int(raw):
    try:
        v = int(float(str(raw).replace(',', '.')))
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def clean(raw):
    s = (raw or '').strip()
    return s or None


def wanted(kind, purpose, body):
    """Легкові авто й пікапи; вантажівки, автобуси, мотоцикли, причепи — ні.
    У файлах за роки «ЛЕГКОВИЙ» — у колонці KIND, у поточному файлі — у колонці purpose."""
    return 'ЛЕГКОВИЙ' in ((kind or '').upper(), (purpose or '').upper()) or 'ПІКАП' in (body or '').upper()


def parse_row(r):
    """Рядок CSV (ключі в нижньому регістрі) → кортеж для бази або None."""
    vin = (r.get('vin') or '').strip().upper()
    if not VIN_RE.match(vin):
        return None
    if not wanted(r.get('kind'), r.get('purpose'), r.get('body')):
        return None
    date = norm_date(r.get('d_reg') or r.get('dreg'))
    if not date:
        return None
    # Назва колонки коду дії різна в різні роки: OPER_CODE, operCodeOperas, CD.OPER_CODE||'-'||CD.OPERAS.
    code_raw = next((v for k, v in r.items() if 'oper_code' in k or 'opercode' in k), '') or ''
    name = clean(r.get('oper_name'))
    m = re.match(r'^\s*(\d+)\s*(?:-\s*(.*))?$', code_raw)
    if not m:
        return None
    code = int(m[1])
    if not name and m[2]:
        name = m[2].strip()
    brand, model = clean(r.get('brand')), clean(r.get('model'))
    if not brand or not model:
        return None
    return (
        vin, group_of(vin), date, code, name or str(code), brand, model, to_int(r.get('make_year') or r.get('makeyear')),
        clean(r.get('color')), clean(r.get('body')), clean(r.get('fuel')), to_int(r.get('capacity')),
        to_int(r.get('powerkwt') or r.get('power_kwt')),
    )


def iter_csv(stream):
    raw = io.TextIOWrapper(stream, encoding='utf-8-sig', errors='replace', newline='')
    head = raw.readline()
    delim = ';' if head.count(';') > head.count(',') else ','
    fields = [h.strip().strip('"').lower() for h in next(csv.reader([head], delimiter=delim))]
    if 'vin' not in fields:
        return  # до 2021 року VIN у даних немає
    for row in csv.reader(raw, delimiter=delim):
        if len(row) >= len(fields):
            yield dict(zip(fields, row))


def iter_file(path):
    if path.lower().endswith('.zip'):
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                if name.lower().endswith('.csv'):
                    with z.open(name) as f:
                        yield from iter_csv(f)
    else:
        with open(path, 'rb') as f:
            yield from iter_csv(f)


def source_urls():
    urls = []
    for ds in DATASETS:
        req = urllib.request.Request(CKAN + ds, headers={'User-Agent': USER_AGENT})
        data = json.load(urllib.request.urlopen(req, timeout=120))['result']
        for res in data['resources']:
            url = res.get('url') or ''
            if url.lower().endswith(('.zip', '.csv')):
                # Лише HTTPS і лише data.gov.ua: дані після збирання підписуються, тож чужа адреса
                # в описі набору (підміна, помилка) не повинна потрапити в довідник.
                if not url.startswith(ALLOWED_SOURCE):
                    sys.exit(f'Неочікуване джерело даних: {url}')
                urls.append(url)
    return urls


def download(url, folder):
    path = os.path.join(folder, re.sub(r'[^A-Za-z0-9._-]', '_', url.rsplit('/', 1)[-1]))
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=600) as r, open(path, 'wb') as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    return path


def load(db, paths):
    db.execute('''CREATE TABLE IF NOT EXISTS ops (
        vin TEXT, grp TEXT, date TEXT, code INTEGER, name TEXT, brand TEXT, model TEXT, year INTEGER,
        color TEXT, body TEXT, fuel TEXT, capacity INTEGER, power INTEGER,
        UNIQUE (vin, date, code))''')
    total = 0
    for path in paths:
        batch = []
        for r in iter_file(path):
            row = parse_row(r)
            if row:
                batch.append(row)
            if len(batch) >= 50_000:
                db.executemany('INSERT OR IGNORE INTO ops VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', batch)
                total += len(batch)
                batch = []
        db.executemany('INSERT OR IGNORE INTO ops VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', batch)
        total += len(batch)
        db.commit()
        print(f'{os.path.basename(path)}: {total} рядків', flush=True)
    db.execute('CREATE INDEX IF NOT EXISTS ops_grp ON ops (grp, vin, date)')


def signer():
    key = os.environ.get('MVS_SIGNING_KEY', '').strip()
    if not re.fullmatch(r'[0-9a-f]{64}', key):
        sys.exit('MVS_SIGNING_KEY: потрібен 32-байтний ключ Ed25519 у hex')
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(key))
    return lambda data: private.sign(data).hex()


class Dict:
    """Повторювані рядки файлу (марки, кольори, кузови, пальне) — один раз, у записах — номер."""

    def __init__(self):
        self.items, self.index = [], {}

    def __call__(self, value):
        if value is None:
            return None
        if value not in self.index:
            self.index[value] = len(self.items)
            self.items.append(value)
        return self.index[value]


def build_groups(db, out_dir, sign):
    """Файл групи — текст: 1-й рядок — підпис Ed25519 (hex) решти файлу, далі — JSON (UTF-8)."""
    as_of = db.execute('SELECT MAX(date) FROM ops').fetchone()[0]
    folder = os.path.join(out_dir, 'v1')
    os.makedirs(folder, exist_ok=True)
    cars_total = 0
    for i in range(4096):
        grp = f'{i:03x}'
        cars, names = {}, {}
        brands, colors, bodies, fuels = Dict(), Dict(), Dict(), Dict()
        rows = {}
        for vin, date, code, name, brand, model, year, color, body, fuel, cap, power in db.execute(
                'SELECT vin, date, code, name, brand, model, year, color, body, fuel, capacity, power '
                'FROM ops WHERE grp = ? ORDER BY vin, date', (grp,)):
            names[str(code)] = name
            prev = rows.get(vin)
            # Найсвіжіші дані — з останньої дії (колір могли змінити); порожнє не затирає відоме.
            cur = [brand, model, year, color, body, fuel, cap, power]
            rows[vin] = [c if c is not None else (prev[k] if prev else None) for k, c in enumerate(cur)]
            cars.setdefault(vin, []).append([date, code])
        packed = {}
        for vin, (brand, model, year, color, body, fuel, cap, power) in rows.items():
            packed[vin] = [brands(brand), model, year, colors(color), bodies(body), fuels(fuel), cap, power, cars[vin]]
        payload = json.dumps({'v': FORMAT_VERSION, 'asOf': as_of, 'o': names, 'b': brands.items, 'c': colors.items,
                              'k': bodies.items, 'f': fuels.items, 'cars': packed},
                             ensure_ascii=False, separators=(',', ':'))
        data = payload.encode('utf-8')
        with open(os.path.join(folder, f'{grp}.txt'), 'wb') as f:
            f.write(sign(data).encode('ascii') + b'\n' + data)
        cars_total += len(packed)
    meta = json.dumps({'v': FORMAT_VERSION, 'asOf': as_of, 'cars': cars_total, 'groups': 4096},
                      separators=(',', ':')).encode('utf-8')
    with open(os.path.join(folder, 'meta.txt'), 'wb') as f:
        f.write(sign(meta).encode('ascii') + b'\n' + meta)
    print(f'Готово: {cars_total} авто, дані станом на {as_of}', flush=True)


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    out_dir, files = sys.argv[1], sys.argv[2:]
    sign = signer()
    with tempfile.TemporaryDirectory() as tmp:
        if not files:
            files = [download(u, tmp) for u in source_urls()]
        db = sqlite3.connect(os.path.join(tmp, 'ops.sqlite'))
        load(db, files)
        build_groups(db, out_dir, sign)
        db.close()


if __name__ == '__main__':
    main()
