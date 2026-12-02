"""Explicit, one-shot photo replacement. No card import or automatic mutation retry.

Seller API: /v1/product/pictures/import replaces the complete ordinary gallery;
images[0] is primary, maximum 30. Status is /v2/product/pictures/info.
An accepted import is not evidence of publication or successful image processing.
"""
import json
import io
import time
import uuid
import zipfile
from urllib.parse import urlsplit

import httpx

from .common import TransferError
from .mp_ozon import API


class PhotoReplacement:
    def __init__(self, transfer):
        self.transfer = transfer
        self.store = transfer.store
        with self.store._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS transfer_photos (id TEXT PRIMARY KEY, state TEXT, payload TEXT)")

    def _save(self, job):
        with self.store._connect() as db:
            db.execute("INSERT OR REPLACE INTO transfer_photos VALUES (?,?,?)", (job['id'], job['state'], json.dumps(job, ensure_ascii=False)))

    def get(self, ident):
        with self.store._connect() as db:
            row = db.execute("SELECT payload, state FROM transfer_photos WHERE id=?", (ident,)).fetchone()
        if not row:
            raise TransferError('Предпросмотр не найден')
        job = json.loads(row[0])
        job['state'] = row[1]
        return job

    def _check_photos(self, photos):
        return [self._read_photo(url)[1] for url in photos]

    def _read_photo(self, url):
        # Do not let untrusted card URLs become an SSRF proxy; redirects disabled.
        with httpx.Client(timeout=30, follow_redirects=False) as client:
            for url in [url]:
                parsed = urlsplit(url)
                host = parsed.hostname or ''
                if parsed.scheme != 'https' or parsed.port not in (None, 443) or parsed.username or parsed.password or not (host.endswith('.wbbasket.ru') or host.endswith('.wbcontent.net')):
                    raise TransferError('Для проверки нужны прямые публичные ссылки CDN WB')
                try:
                    with client.stream('GET', url) as response:
                        if response.status_code != 200:
                            raise TransferError('Фото WB недоступно извне без авторизации')
                        kind = response.headers.get('content-type', '').split(';')[0].lower()
                        if kind not in ('image/jpeg', 'image/png', 'image/webp'):
                            raise TransferError('Источник должен отдавать JPG, PNG или WebP')
                        size = 0
                        chunks = []
                        for chunk in response.iter_bytes():
                            size += len(chunk)
                            if size > 10 * 1024 * 1024:
                                raise TransferError('Фото превышает безопасный предел 10 МБ')
                            chunks.append(chunk)
                        if not size:
                            raise TransferError('Пустое фото WB')
                        return b''.join(chunks), kind
                except httpx.HTTPError:
                    raise TransferError('Не удалось проверить доступность фото WB') from None

    def _snapshot(self, source, target, article, offers):
        src, dst = self.transfer._cabinet(source), self.transfer._cabinet(target)
        if src.marketplace != 'wildberries' or dst.marketplace != 'ozon':
            raise TransferError('Для замены фото выберите источник WB и получателя Ozon')
        wb, oz = self.transfer.client(src), self.transfer.client(dst)
        try:
            card = wb.find_card(article)
            if not card:
                raise TransferError('Карточка WB не найдена')
            photos = list(dict.fromkeys(p['big'] for p in card.get('photos', []) if p.get('big')))
            if not 1 <= len(photos) <= 30:
                raise TransferError('Нужно от 1 до 30 фотографий WB; список не обрезается')
            for url in photos:
                parsed = urlsplit(url)
                if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
                    raise TransferError('Фото WB должно иметь публичную HTTPS-ссылку')
            formats = self._check_photos(photos)
            items = oz.post('/v3/product/info/list', {'offer_id': offers}).get('items') or []
            by_offer = {i.get('offer_id'): i for i in items}
            targets = []
            blockers = []
            if not all(f in ('image/jpeg', 'image/png') for f in formats):
                blockers.append('WB отдаёт WebP: Seller API нужны публичные HTTPS-ссылки JPG/PNG. Скачайте ZIP JPG для ручной загрузки.')
            for offer in offers:
                item = by_offer.get(offer)
                if not item or not item.get('id') or item.get('is_archived'):
                    raise TransferError(f'Нет действующего товара Ozon с точным offer_id: {offer}')
                images = item.get('images')
                primary = item.get('primary_image') or []
                if isinstance(primary, str):
                    primary = [primary]
                old = primary + (images or []) if isinstance(images, list) else None
                if item.get('color_image'):
                    blockers.append(f'{offer}: есть образец цвета; его сохранение при замене не подтверждено, автоматическая отправка заблокирована.')
                elif 'color_image' not in item:
                    blockers.append(f'{offer}: Ozon не вернул сведения об образце цвета; сохранность медиа не подтверждена.')
                targets.append({'offer_id': offer, 'product_id': item['id'], 'title': item.get('name', ''),
                                'color_image': item.get('color_image') or '',
                                'photos': list(dict.fromkeys(old)) if old is not None and all(isinstance(p, str) for p in old) else None})
            return {'nm_id': card['nmID'], 'vendor_code': card.get('vendorCode'), 'title': card.get('title'), 'photos': photos,
                    'formats': formats, 'api_supported': not blockers, 'api_blockers': blockers, 'targets': targets}
        finally:
            wb.close()
            oz.close()

    def preview(self, source, target, article, offers):
        if not isinstance(article, str) or not article.strip() or len(article) > 200:
            raise TransferError('Укажите один артикул или nmID WB')
        if not isinstance(offers, list) or not 1 <= len(offers) <= 100 or any(not isinstance(o, str) or not o.strip() or len(o) > 200 for o in offers):
            raise TransferError('Укажите от 1 до 100 точных offer_id Ozon')
        offers = list(dict.fromkeys(o.strip() for o in offers))
        job = {'id': uuid.uuid4().hex, 'state': 'preview', 'created': time.time(), 'source': source, 'target': target,
               'article': article.strip(), 'offers': offers, 'results': []}
        job['snapshot'] = self._snapshot(source, target, job['article'], offers)
        self._save(job)
        return job

    def apply(self, ident, confirmed):
        if confirmed is not True:
            raise TransferError('Нужно явное подтверждение замены всех фото')
        job = self.get(ident)
        if job['state'] != 'preview' or time.time() - job['created'] > 900:
            raise TransferError('Предпросмотр использован или истёк; повторная отправка запрещена')
        fresh = self._snapshot(job['source'], job['target'], job['article'], job['offers'])
        if fresh != job['snapshot']:
            raise TransferError('Фото или товары изменились. Постройте новый предпросмотр')
        if fresh.get('api_supported') is False:
            raise TransferError(' '.join(fresh.get('api_blockers') or ['Автоматическая замена медиа заблокирована']))
        # Cross-thread/process CAS BEFORE any remote mutation. Persist uncertainty on crash.
        with self.store._connect() as db:
            changed = db.execute("UPDATE transfer_photos SET state='applying' WHERE id=? AND state='preview'", (ident,)).rowcount
        if changed != 1:
            raise TransferError('Этот запрос уже отправлялся; автоматический повтор запрещён')
        job['state'] = 'submitted'
        job['results'] = [{'offer_id': t['offer_id'], 'product_id': t['product_id'], 'state': 'unknown',
                           'message': 'Отправка могла состояться; повтор запрещён'} for t in fresh['targets']]
        self._save(job)
        cabinet = self.transfer._cabinet(job['target'])
        with httpx.Client(timeout=90) as client:
            for row in job['results']:
                try:
                    body = {'product_id': row['product_id'], 'images': fresh['photos']}
                    response = client.post(API + '/v1/product/pictures/import', headers={'Client-Id': cabinet.client_id, 'Api-Key': cabinet.token}, json=body)
                    if response.is_success:
                        row.update(state='pending', message='Запрос принят. Обработка и публикация фото ещё не подтверждены', response=response.json())
                    elif 400 <= response.status_code < 500 and response.status_code != 408:
                        row.update(state='rejected', message=f'Ozon отклонил запрос: HTTP {response.status_code}')
                    else:
                        row['message'] = f'Неопределённый результат HTTP {response.status_code}; не повторять автоматически'
                except (httpx.HTTPError, ValueError):
                    pass
                self._save(job)
        return job

    def download_zip(self, ident):
        """Authenticated attachment only: no public route, hosting or Ozon mutation."""
        try:
            from PIL import Image, ImageOps, UnidentifiedImageError
        except ImportError:
            raise TransferError('Для экспорта JPG установите runtime-зависимость Pillow') from None
        job = self.get(ident)
        # Re-check cabinet access even for a stored preview.
        self.transfer._cabinet(job['source'])
        self.transfer._cabinet(job['target'])
        out = io.BytesIO()
        total = 0
        try:
            with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_STORED) as archive:
                for i, url in enumerate(job['snapshot']['photos'], 1):
                    content, _ = self._read_photo(url)
                    with Image.open(io.BytesIO(content)) as original:
                        if original.width * original.height > 32_000_000:
                            raise TransferError('Фото слишком велико для безопасного преобразования')
                        image = ImageOps.exif_transpose(original).convert('RGBA')
                        canvas = Image.new('RGB', image.size, 'white')
                        canvas.paste(image, mask=image.getchannel('A'))
                        encoded = io.BytesIO()
                        canvas.save(encoded, format='JPEG', quality=95, optimize=True)
                        data = encoded.getvalue()
                        total += len(data)
                        if len(data) > 10 * 1024 * 1024 or total > 100 * 1024 * 1024:
                            raise TransferError('Результат превышает безопасный размер JPG/ZIP')
                        archive.writestr(f'{i:02d}.jpg', data)
                archive.writestr('recipients.json', json.dumps({'wb_nm_id': job['snapshot']['nm_id'], 'offer_ids': job['offers'],
                    'instruction': 'Upload JPG files manually to each existing Ozon offer_id. Keep numeric order; 01.jpg is primary. This ZIP has not changed Ozon products.'}, ensure_ascii=False, indent=2))
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            raise TransferError('Не удалось безопасно преобразовать фото WB в JPG') from None
        return out.getvalue()

    def status(self, ident):
        job = self.get(ident)
        if job['state'] == 'preview' or not job['results']:
            return job
        oz = self.transfer.client(self.transfer._cabinet(job['target']))
        try:
            info = oz.post('/v2/product/pictures/info', {'product_id': [str(r['product_id']) for r in job['results']]})
            job['processing_info'] = info
            job['status_message'] = 'Ответ Ozon об обработке ниже. Принятие запроса не подтверждает публикацию.'
        finally:
            oz.close()
        return job
