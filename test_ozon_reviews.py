"""Ozon isolation, complete history, existing replies and uncertain delivery."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from app.models import InboxItem, ReplyDraft
from app.services.cabinets import Cabinet
from app.services.complaints import ComplaintService
from app.services.ozon_reviews import OzonReviewClient
from app.services.publishing import ReplyPublisher
from app.services.replies import ReplyService
from app.services.review_composer import PhraseStore, ReviewComposer
from app.services.review_list import ReviewList
from app.services.wb_client import WBApiError, WBDeliveryUncertain
from app.storage import DraftStore


def raw(review_id="same", **values):
    return {"id": review_id, "sku": 111, "text": "Хорошие брюки", "rating": 5,
            "published_at": "2026-11-30T12:00:00Z", "order_status": "DELIVERED", "status": "NEW", "comments_amount": 0, **values}


def item(cabinet="oz", review_id="same", **values):
    return InboxItem(id=f"ozon:{cabinet}:{review_id}", remote_id=review_id, cabinet_id=cabinet,
                     marketplace="ozon", item_type="review", text="Отзыв", rating=5, **values)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def run_transport(self, handler, operation):
        real = httpx.AsyncClient
        def factory(**kwargs):
            return real(transport=httpx.MockTransport(handler), **kwargs)
        with patch("app.services.ozon_reviews.httpx.AsyncClient", factory), patch("app.services.ozon_reviews.asyncio.sleep", new=AsyncMock()):
            return await operation(OzonReviewClient("fake-secret", "42", "oz"))

    async def test_v2_history_pages_deduplicate_and_namespace(self):
        calls = []
        def handler(request):
            body = json.loads(request.content)
            if request.url.path == "/v3/product/info/list":
                self.assertEqual(body, {"sku": ["111"]})
                return httpx.Response(200, json={"items": [{"sku": 111, "name": "Брюки Ozon", "offer_id": "ozon-article"}]})
            calls.append(body)
            self.assertEqual(request.headers["Client-Id"], "42")
            self.assertEqual(request.headers["Api-Key"], "fake-secret")
            self.assertEqual(request.url.path, "/v2/review/list")
            if not body["last_id"]:
                return httpx.Response(200, json={"reviews": [raw()], "last_id": "cursor", "has_next": True})
            return httpx.Response(200, json={"reviews": [raw(), raw("second", status="PROCESSED")], "last_id": "end", "has_next": False})
        items = await self.run_transport(handler, lambda c: c.fetch_history())
        self.assertEqual([x.id for x in items], ["ozon:oz:same", "ozon:oz:second"])
        self.assertEqual(items[0].remote_id, "same")
        self.assertEqual(items[0].product_name, "Брюки Ozon")
        self.assertEqual(items[0].vendor_code, "ozon-article")
        self.assertIsNone(items[0].author_name)  # Seller API does not expose the author's name.
        self.assertEqual(items[0].order_status.value, "buyout")
        self.assertEqual(items[1].remote_reply_status, "")  # PROCESSED is not an answer.
        self.assertEqual(calls[0]["status"], "ALL")
        self.assertEqual(calls[1]["last_id"], "cursor")

    async def test_pagination_loop_or_partial_error_never_returns_partial_history(self):
        for bad in (httpx.Response(200, json={"reviews": [raw()], "has_next": True, "last_id": ""}), httpx.Response(403)):
            def handler(request):
                return bad
            with self.assertRaises(WBApiError):
                await self.run_transport(handler, lambda c: c.fetch_history())

    async def test_comments_all_pages_and_owner_not_other_customer(self):
        calls = []
        def handler(request):
            body = json.loads(request.content)
            calls.append(body["offset"])
            if body["offset"] == 0:
                return httpx.Response(200, json={"comments": [{"id": str(i), "is_owner": False, "text": "Buyer"} for i in range(100)], "offset": 100})
            return httpx.Response(200, json={"comments": [{"id": "owner", "is_owner": True, "is_published": True, "text": "Наш ответ"}], "offset": 101})
        async def operation(client):
            async with client._client() as http:
                return client.owner_reply(await client.comments(http, "same"))
        self.assertEqual(await self.run_transport(handler, operation), ("published", "Наш ответ"))
        self.assertEqual(calls, [0, 100])

    async def test_owner_pending_and_rejected_do_not_become_published(self):
        for flag, expected in (({}, "pending"), ({"is_rejected": True}, "rejected"), ({"is_published": True}, "published")):
            self.assertEqual(OzonReviewClient.owner_reply([{"is_owner": True, "text": "Ответ", **flag}])[0], expected)
        self.assertEqual(OzonReviewClient.owner_reply([{"is_owner": False}]), ("", ""))

    async def test_publish_uses_remote_id_and_comment_receipt(self):
        paths = []
        def handler(request):
            paths.append(request.url.path)
            if request.url.path.endswith("/list"):
                return httpx.Response(200, json={"comments": [], "offset": 0})
            self.assertEqual(json.loads(request.content), {"review_id": "same", "text": "Спасибо!", "mark_review_as_processed": True})
            return httpx.Response(200, json={"comment_id": "comment-123"})
        result = await self.run_transport(handler, lambda c: c.publish(item(), "Спасибо!"))
        self.assertEqual(result, {"comment_id": "comment-123", "moderation": "pending"})
        self.assertEqual(paths, ["/v1/review/comment/list", "/v1/review/comment/create"])

    async def test_preflight_owner_blocks_write(self):
        paths = []
        def handler(request):
            paths.append(request.url.path)
            return httpx.Response(200, json={"comments": [{"is_owner": True, "is_published": True, "text": "Уже ответили"}], "offset": 1})
        with self.assertRaises(WBApiError):
            await self.run_transport(handler, lambda c: c.publish(item(), "Спасибо!"))
        self.assertEqual(paths, ["/v1/review/comment/list"])

    async def test_ambiguous_write_response_is_uncertain_without_retry(self):
        for response in (httpx.Response(500), httpx.Response(200, json={}), httpx.Response(200, text="bad")):
            writes = []
            def handler(request):
                if request.url.path.endswith("/list"):
                    return httpx.Response(200, json={"comments": [], "offset": 0})
                writes.append(request)
                return response
            with self.assertRaises(WBDeliveryUncertain):
                await self.run_transport(handler, lambda c: c.publish(item(), "Спасибо!"))
            self.assertEqual(len(writes), 1)

    async def test_subscription_error_is_explicit_and_never_exposes_key(self):
        def handler(request):
            return httpx.Response(403, text="fake-secret")
        with self.assertRaises(WBApiError) as error:
            await self.run_transport(handler, lambda c: c.fetch_history())
        self.assertIn("подписку", str(error.exception))
        self.assertNotIn("fake-secret", str(error.exception))

    async def test_rating_only_api_restriction_is_explicit_and_definitive(self):
        def handler(request):
            if request.url.path.endswith("/list"):
                return httpx.Response(200, json={"comments": [], "offset": 0})
            return httpx.Response(400, json={"code": 3, "message": "createComment: cannot comment on empty review"})
        with self.assertRaises(WBApiError) as error:
            await self.run_transport(handler, lambda c: c.publish(item(), "Спасибо!"))
        self.assertNotIsInstance(error.exception, WBDeliveryUncertain)
        self.assertIn("без текста", str(error.exception))

    async def test_review_photos_come_from_ozon_detail(self):
        def handler(request):
            if request.url.path == "/v2/review/list":
                return httpx.Response(200, json={"reviews": [raw(photos_amount=1)], "has_next": False, "last_id": "same"})
            if request.url.path == "/v2/review/info":
                return httpx.Response(200, json={"id": "same", "photos": [{"url": "https://cdn.ozon.ru/review.jpg"}, {"url": "javascript:bad"}]})
            return httpx.Response(200, json={"items": []})
        reviews = await self.run_transport(handler, lambda c: c.fetch_history())
        self.assertEqual(reviews[0].review_photos[0].url, "https://cdn.ozon.ru/review.jpg")
        self.assertEqual(len(reviews[0].review_photos), 1)

    async def test_catalog_permission_does_not_block_reviews_and_is_reported(self):
        def handler(request):
            if request.url.path == "/v2/review/list":
                return httpx.Response(200, json={"reviews": [raw()], "has_next": False, "last_id": "same"})
            return httpx.Response(403)
        async def operation(client):
            reviews = await client.fetch_history()
            self.assertEqual(len(reviews), 1)
            self.assertIsNone(reviews[0].product_name)
            self.assertEqual(len(client.warnings), 1)
            self.assertIn("каталог Ozon недоступен", client.warnings[0])
        await self.run_transport(handler, operation)


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = DraftStore("sqlite:///" + str(self.root / "test.db"))
        self.ozon = item()
        self.store.save_inbox([self.ozon])
        self.store.save_generated(ReplyDraft(item_id=self.ozon.id, text="Спасибо!"))
        self.settings = SimpleNamespace(dry_run=False, cabinets_json="[]", feedbacks_api_base_url="https://wb.invalid")
        self.cabinet = Cabinet(id="oz", name="Ozon", token="fake", marketplace="ozon", client_id="42")

    def publisher(self, factory):
        return ReplyPublisher(self.store, self.settings, lambda _: [self.cabinet],
                              client_factory=lambda *args: self.fail("Ozon reached WB transport"), ozon_client_factory=factory)

    async def test_routing_pending_receipt_and_durable_retry_block(self):
        transport = SimpleNamespace(publish=AsyncMock(return_value={"comment_id": "remote-comment", "moderation": "pending"}))
        pub = self.publisher(lambda *args: transport)
        receipt = await pub.send(self.ozon.id, "Спасибо!")
        self.assertTrue(receipt["sent"])
        self.assertFalse(receipt["published"])
        self.assertEqual(self.store.list_audit()[0]["event"], "ozon_reply_accepted")
        self.assertTrue(self.store.get(self.ozon.id).published)
        self.assertEqual(self.store.get_inbox(self.ozon.id).remote_reply_status, "pending")
        self.assertEqual(self.store.get_setting("ozon_comment_id:" + self.ozon.id, ""), "remote-comment")
        self.store.save_inbox([self.ozon])  # delayed marketplace read cannot clear accepted receipt
        self.assertEqual(self.store.get_inbox(self.ozon.id).remote_reply_status, "pending")
        with self.assertRaises(HTTPException):
            await self.publisher(lambda *args: transport).send(self.ozon.id, "Повторно")
        self.assertEqual(transport.publish.await_count, 1)

    async def test_uncertain_write_and_dry_run(self):
        transport = SimpleNamespace(publish=AsyncMock(side_effect=WBDeliveryUncertain("Ozon timeout")))
        self.settings.dry_run = True
        with self.assertRaises(HTTPException):
            await self.publisher(lambda *args: transport).send(self.ozon.id, "Спасибо!")
        transport.publish.assert_not_awaited()
        self.settings.dry_run = False
        with self.assertRaises(HTTPException):
            await self.publisher(lambda *args: transport).send(self.ozon.id, "Спасибо!")
        self.assertEqual(self.store.get_setting("reply_delivery:" + self.ozon.id, ""), "uncertain")
        with self.assertRaises(HTTPException):
            await self.publisher(lambda *args: transport).send(self.ozon.id, "Спасибо ещё!")
        self.assertEqual(transport.publish.await_count, 1)

    async def test_cabinet_marketplace_mismatch_blocks_transport(self):
        self.cabinet = self.cabinet.with_changes(marketplace="wildberries")
        with self.assertRaises(HTTPException):
            await self.publisher(lambda *args: self.fail("Transport called")).send(self.ozon.id, "Спасибо!")

    async def test_alias_cabinets_share_same_remote_delivery_claim(self):
        duplicate = item("alias")
        alias = self.cabinet.with_changes(id="alias")
        self.store.save_inbox([duplicate])
        self.store.save_generated(ReplyDraft(item_id=duplicate.id, text="Спасибо!"))
        transport = SimpleNamespace(publish=AsyncMock(return_value={"comment_id": "remote-comment", "moderation": "pending"}))
        publisher = ReplyPublisher(self.store, self.settings, lambda _: [self.cabinet, alias], ozon_client_factory=lambda *args: transport)
        results = await asyncio.gather(publisher.send(self.ozon.id, "Спасибо!"), publisher.send(duplicate.id, "Спасибо!"), return_exceptions=True)
        self.assertIsInstance(results[1], HTTPException)
        self.assertEqual(transport.publish.await_count, 1)
        self.assertEqual(self.store.get_setting("reply_delivery:" + duplicate.id, ""), "")

    async def test_ids_product_metadata_and_statuses_are_isolated(self):
        wb = InboxItem(id="same", cabinet_id="wb", marketplace="wildberries", item_type="review", text="WB", product_id=111)
        second = item("second", remote_reply_status="published", remote_reply_text="Ответ кабинета 2")
        pending = item("third", remote_reply_status="pending", remote_reply_text="На модерации")
        rejected = item("fourth", remote_reply_status="rejected", remote_reply_text="Отклонён")
        self.store.save_inbox([wb, second, pending, rejected])
        reviews = ReviewList(self.store, product_names=lambda: {111: "Товар WB"}, vendor_path=str(self.root / "no-vendor.json"))
        data = reviews.query(marketplace="ozon")
        self.assertEqual(data["total"], 4)
        self.assertEqual(data["counts"]["unanswered"], 1)
        self.assertEqual(data["counts"]["published"], 1)
        self.assertEqual(data["counts"]["moderation"], 1)
        self.assertEqual(data["counts"]["rejected"], 1)
        self.assertTrue(all(not row["product_name"] for row in data["items"]))
        self.assertEqual(len(self.store.list_inbox(marketplace="ozon")), 1)
        self.assertEqual(len(self.store.list_inbox(marketplace="wildberries")), 1)
        self.assertEqual(self.store.get_inbox(wb.id).text, "WB")

    async def test_shared_phrase_bank_and_platform_wording_without_wb_regression(self):
        phrases = PhraseStore(str(self.root / "phrases.json"))
        phrases.update("delivery_issue", ["Обратитесь в поддержку Wildberries по поводу доставки."])
        service = ReplyService(composer=ReviewComposer(phrases))
        ozon = self.ozon.model_copy(update={"text": "Курьер потерял заказ, доставка ужасная", "rating": 1})
        text = service.draft(ozon).text
        self.assertIn("поддержку Ozon", text)
        self.assertNotIn("Wildberries", text)
        self.assertEqual(service.draft(ozon).source, "individual")
        wb = ozon.model_copy(update={"marketplace": "wildberries", "id": "wb"})
        self.assertIn("поддержку Wildberries", service.draft(wb).text)
        self.assertTrue(service.validate("Обратитесь в Wildberries", ozon))
        self.assertIsNone(ComplaintService().evaluate(ozon))

    async def test_background_sync_preserves_edits_and_never_publishes(self):
        from app import main
        self.store.update_text(self.ozon.id, "Ручной текст оператора")
        old_wb = InboxItem(id="same", cabinet_id="wb", item_type="review", text="WB не менять")
        self.store.save_inbox([old_wb])
        incoming = [self.ozon, item("oz", "new"), item("oz", "answered", remote_reply_status="published", remote_reply_text="Ответ из кабинета")]
        gate = asyncio.Event()
        async def fetch():
            await gate.wait()
            return incoming
        fake = SimpleNamespace(fetch_history=AsyncMock(side_effect=fetch), publish=AsyncMock())
        service = ReplyService(composer=ReviewComposer(PhraseStore(str(self.root / "phrases.json"))))
        with patch.object(main, "configured_cabinets", return_value=[self.cabinet]), patch.object(main, "draft_store", self.store), \
                patch.object(main, "reply_service", service), patch.object(main, "OzonReviewClient", return_value=fake), \
                patch.object(main, "_ozon_sync_locks", {}), patch.object(main, "_ozon_sync_tasks", set()):
            first = await main.sync_ozon_reviews("oz")
            second = await main.sync_ozon_reviews("oz")
            self.assertEqual(first["status"], "running")
            self.assertEqual(second, first)
            self.assertEqual(len(main._ozon_sync_tasks), 1)
            gate.set()
            await asyncio.gather(*main._ozon_sync_tasks)
            status = main.ozon_reviews_sync_status("oz")
            self.assertEqual(status["status"], "completed")
            self.assertEqual((status["received"], status["drafts_created"], status["published"]), (3, 1, 0))
            self.assertEqual(self.store.get(self.ozon.id).text, "Ручной текст оператора")
            self.assertIsNone(self.store.get("ozon:oz:answered"))
            self.assertEqual(self.store.get_inbox("same").text, "WB не менять")
            fake.publish.assert_not_awaited()
            self.assertEqual(fake.fetch_history.await_count, 1)

    async def test_background_sync_error_preserves_old_queue_and_drafts(self):
        from app import main
        fake = SimpleNamespace(fetch_history=AsyncMock(side_effect=WBApiError("Ozon API 429")))
        with patch.object(main, "configured_cabinets", return_value=[self.cabinet]), patch.object(main, "draft_store", self.store), \
                patch.object(main, "OzonReviewClient", return_value=fake), patch.object(main, "_ozon_sync_locks", {}), \
                patch.object(main, "_ozon_sync_tasks", set()):
            await main.sync_ozon_reviews("oz")
            await asyncio.gather(*main._ozon_sync_tasks)
            status = main.ozon_reviews_sync_status("oz")
            self.assertEqual(status["status"], "error")
            self.assertIn("429", status["error"])
            self.assertEqual(status["received"], 0)
            self.assertEqual(self.store.get_inbox(self.ozon.id).text, self.ozon.text)
            self.assertEqual(self.store.get(self.ozon.id).text, "Спасибо!")

    async def test_independent_worker_store_respects_active_sqlite_lease(self):
        from app import main
        gate = asyncio.Event()
        async def fetch():
            await gate.wait()
            return []
        fake = SimpleNamespace(fetch_history=AsyncMock(side_effect=fetch))
        other_store = DraftStore("sqlite:///" + str(self.store.path))
        with patch.object(main, "configured_cabinets", return_value=[self.cabinet]), patch.object(main, "draft_store", self.store), \
                patch.object(main, "OzonReviewClient", return_value=fake), patch.object(main, "_ozon_sync_locks", {}), \
                patch.object(main, "_ozon_sync_tasks", set()):
            first = await main.sync_ozon_reviews("oz")
            with patch.object(main, "draft_store", other_store), patch.object(main, "_ozon_sync_locks", {}):
                second = await main.sync_ozon_reviews("oz")
                self.assertEqual(first, second)
                self.assertEqual(main.ozon_reviews_sync_status("oz")["status"], "running")
            self.assertEqual(len(main._ozon_sync_tasks), 1)
            gate.set()
            await asyncio.gather(*main._ozon_sync_tasks)
            self.assertEqual(fake.fetch_history.await_count, 1)

    async def test_expired_worker_lease_is_error_and_old_owner_cannot_overwrite(self):
        from app import main
        self.store.set_setting("ozon_reviews_job:oz", json.dumps({"status": "running", "_owner": "dead-worker", "_lease_until": 1}))
        with patch.object(main, "configured_cabinets", return_value=[self.cabinet]), patch.object(main, "draft_store", self.store):
            result = main.ozon_reviews_sync_status("oz")
            self.assertEqual(result["status"], "error")
            self.assertNotIn("_owner", result)
            self.assertFalse(main._update_ozon_job("oz", "dead-worker", status="completed"))

    async def test_ozon_list_meta_and_inbox_http_scope(self):
        from app import main
        from fastapi.testclient import TestClient
        reviews = ReviewList(self.store, vendor_path=str(self.root / "no-vendor.json"))
        wb = InboxItem(id="wb", cabinet_id="wb", item_type="review", text="WB")
        self.store.save_inbox([wb])
        # Other auth tests reload app.main in production mode. Authenticate this
        # isolated API assertion explicitly instead of depending on test order.
        with patch.object(main, "configured_cabinets", return_value=[self.cabinet]), patch.object(main, "draft_store", self.store), patch.object(main, "review_list", reviews), \
                patch.object(main.team, "by_token", return_value={"name": "Тест", "role": "owner"}):
            client = TestClient(main.app)
            response = client.get("/api/reviews", params={"marketplace": "ozon", "meta": "true"})
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["total"], 1)
            self.assertTrue(data["meta"]["cabinets"][0]["supported"])
            self.assertTrue(data["meta"]["cabinets"][0]["token_configured"])
            self.assertNotIn("fake", json.dumps(data))
            inbox = client.get("/api/inbox", params={"marketplace": "ozon"}).json()
            self.assertEqual([x["id"] for x in inbox], [self.ozon.id])
