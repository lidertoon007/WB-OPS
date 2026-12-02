import tempfile
import io
import zipfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from app.storage import DraftStore
from app.services.transfer.photos import PhotoReplacement
from app.services.transfer.common import TransferError


class PhotoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = DraftStore('sqlite:///' + str(Path(self.tmp.name) / 'test.db'))
        self.transfer = Mock(store=self.store)
        self.transfer._cabinet.return_value = SimpleNamespace(client_id='test', token='test')
        self.photos = PhotoReplacement(self.transfer)
        self.snapshot = {'nm_id': 1, 'vendor_code': 'wb', 'title': 'Test', 'photos': ['https://basket-1.wbbasket.ru/a.jpg'],
                         'targets': [{'offer_id': 'exact', 'product_id': 2, 'photos': []}]}
        self.photos._snapshot = Mock(return_value=self.snapshot)

    def preview(self):
        return self.photos.preview('wb', 'oz', '1', ['exact'])

    def test_preview_never_mutates(self):
        with patch('httpx.Client') as client:
            job = self.preview()
        client.assert_not_called()
        self.assertEqual(job['state'], 'preview')

    def test_confirmation_and_changed_snapshot_block(self):
        job = self.preview()
        with self.assertRaises(TransferError):
            self.photos.apply(job['id'], 'true')
        self.photos._snapshot.return_value = {**self.snapshot, 'photos': ['changed']}
        with patch('httpx.Client') as client:
            with self.assertRaises(TransferError):
                self.photos.apply(job['id'], True)
        client.assert_not_called()

    def test_photo_only_one_shot_and_pending(self):
        job = self.preview()
        with patch('httpx.Client') as client:
            post = client.return_value.__enter__.return_value.post
            post.return_value = httpx.Response(200, json={'result': {'pictures': []}})
            result = self.photos.apply(job['id'], True)
            self.assertEqual(result['results'][0]['state'], 'pending')
            self.assertEqual(post.call_args.kwargs['json'], {'product_id': 2, 'images': self.snapshot['photos']})
            with self.assertRaises(TransferError):
                self.photos.apply(job['id'], True)
            self.assertEqual(post.call_count, 1)

    def test_timeout_no_retry_persisted_unknown(self):
        job = self.preview()
        with patch('httpx.Client') as client:
            post = client.return_value.__enter__.return_value.post
            post.side_effect = httpx.ReadTimeout('ambiguous')
            result = self.photos.apply(job['id'], True)
            self.assertEqual(result['results'][0]['state'], 'unknown')
            self.assertEqual(post.call_count, 1)
        self.assertEqual(self.photos.get(job['id'])['state'], 'submitted')

    def test_claim_survives_crash_before_payload_save(self):
        job = self.preview()
        with self.store._connect() as db:
            db.execute("UPDATE transfer_photos SET state='applying' WHERE id=?", (job['id'],))
        self.assertEqual(self.photos.get(job['id'])['state'], 'applying')
        with patch('httpx.Client') as client:
            with self.assertRaises(TransferError):
                self.photos.apply(job['id'], True)
        client.assert_not_called()

    def test_ssrf_blocked_webp_download_allowed(self):
        with patch('httpx.Client') as client:
            with self.assertRaises(TransferError):
                self.photos._check_photos(['https://localhost/a.jpg'])
            client.return_value.__enter__.return_value.stream.assert_not_called()
            response = client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value
            response.status_code = 200
            response.headers = {'content-type': 'image/webp'}
            response.iter_bytes.return_value = [b'webp-bytes']
            self.assertEqual(self.photos._check_photos(['https://basket-1.wbbasket.ru/a.webp']), ['image/webp'])

    def test_zip_converts_webp_to_ordered_jpg_without_post(self):
        from PIL import Image
        job = self.preview()
        encoded = io.BytesIO()
        Image.new('RGBA', (32, 48), (0, 128, 255, 128)).save(encoded, format='WEBP', lossless=True)
        self.photos._read_photo = Mock(return_value=(encoded.getvalue(), 'image/webp'))
        with patch('httpx.Client') as client:
            result = self.photos.download_zip(job['id'])
        client.assert_not_called()
        with zipfile.ZipFile(io.BytesIO(result)) as archive:
            self.assertEqual(archive.namelist(), ['01.jpg', 'recipients.json'])
            with Image.open(io.BytesIO(archive.read('01.jpg'))) as image:
                self.assertEqual(image.format, 'JPEG')
                self.assertEqual(image.size, (32, 48))
        self.assertEqual(self.photos.get(job['id'])['state'], 'preview')

    def test_webp_cannot_be_applied(self):
        self.photos._snapshot.return_value = {**self.snapshot, 'api_supported': False, 'api_blockers': ['WebP']}
        job = self.preview()
        with patch('httpx.Client') as client:
            with self.assertRaises(TransferError):
                self.photos.apply(job['id'], True)
        client.assert_not_called()

    def test_exact_offer_no_prefix(self):
        del self.photos._snapshot
        self.photos._check_photos = Mock(return_value=['image/jpeg'])
        self.transfer._cabinet.side_effect = [SimpleNamespace(marketplace='wildberries'), SimpleNamespace(marketplace='ozon')]
        wb, oz = Mock(), Mock()
        wb.find_card.return_value = {'nmID': 1, 'photos': [{'big': 'https://basket-1.wbbasket.ru/a.jpg'}]}
        oz.post.return_value = {'items': [{'id': 2, 'offer_id': 'exact-size'}]}
        self.transfer.client.side_effect = [wb, oz]
        with self.assertRaises(TransferError):
            self.preview()
        wb.fetch.assert_not_called()
        wb.prices.assert_not_called()

    def test_empty_color_image_list_allows_jpeg_nonempty_blocks(self):
        del self.photos._snapshot
        self.photos._check_photos = Mock(return_value=['image/jpeg'])
        src = SimpleNamespace(marketplace='wildberries')
        dst = SimpleNamespace(marketplace='ozon')
        self.transfer._cabinet.side_effect = [src, dst, src, dst]
        wb, oz = Mock(), Mock()
        wb.find_card.return_value = {'nmID': 1, 'photos': [{'big': 'https://basket-1.wbbasket.ru/a.jpg'}]}
        item = {'id': 2, 'offer_id': 'exact', 'images': [], 'color_image': []}
        oz.post.return_value = {'items': [item]}
        self.transfer.client.side_effect = [wb, oz, wb, oz]
        job = self.preview()
        self.assertTrue(job['snapshot']['api_supported'])
        item['color_image'] = ['https://cdn.ozon.ru/color.jpg']
        job = self.preview()
        self.assertFalse(job['snapshot']['api_supported'])
        self.assertIn('образец цвета', job['snapshot']['api_blockers'][0])


if __name__ == '__main__':
    unittest.main()
