"""Ozon Seller reviews. Only explicit operator publication; never retry a write.

Official API: https://dev.ozon.ru/start/367-Metody-upravleniia-otzyvami-v-Seller-API
v2 list: https://dev.ozon.ru/news/695-Obnovleniia-v-metodakh-dlia-raboty-s-otzyvami-i-voprosami-v-Seller-API/
The v2 ALL request and response were also verified read-only against Seller API.
Access depends on the seller's reviews subscription and API-key permissions.
"""
import asyncio
from datetime import datetime

import httpx

from app.models import InboxItem, ItemType, OrderStatus
from app.services.wb_client import WBApiError, WBDeliveryUncertain, _review_photos


class OzonReviewClient:
    def __init__(self, token: str, client_id: str, cabinet_id: str, base_url="https://api-seller.ozon.ru"):
        self.token, self.client_id, self.cabinet_id = token, client_id, cabinet_id
        self.base_url = base_url.rstrip("/")
        self.warnings = []

    def _client(self):
        if not self.token or not self.client_id:
            raise WBApiError("Для отзывов Ozon нужны Client ID и API-ключ кабинета")
        return httpx.AsyncClient(base_url=self.base_url, headers={"Client-Id": self.client_id, "Api-Key": self.token}, timeout=30)

    @staticmethod
    async def _read(client, path, body):
        try:
            response = await client.post(path, json=body)
        except httpx.RequestError as exc:
            raise WBApiError("Не удалось загрузить отзывы Ozon. Данные и черновики сохранены.") from exc
        OzonReviewClient._check_error(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise WBApiError("Ozon API вернул некорректный JSON") from exc
        if not isinstance(payload, dict):
            raise WBApiError("Ozon API вернул некорректный ответ")
        return payload

    @staticmethod
    def _check_error(response):
        if response.status_code == 400:
            try:
                message = str(response.json().get("message", ""))
            except (ValueError, AttributeError):
                message = ""
            if "cannot comment on empty review" in message.lower():
                raise WBApiError("Ozon API 400: Ozon не разрешает отвечать на оценку без текста отзыва")
        if response.status_code in (401, 403, 402):
            raise WBApiError(f"Ozon API {response.status_code}: проверьте API-ключ, права на отзывы и активную подписку «Управление отзывами» в Ozon Seller")
        if response.status_code == 429:
            raise WBApiError("Ozon API 429: превышен лимит запросов; повторите загрузку позже")
        if response.status_code >= 400:
            raise WBApiError(f"Ozon API {response.status_code}: запрос не принят")

    async def comments(self, client, review_id):
        comments, offset, seen_offsets = [], 0, set()
        for _ in range(1000):
            payload = await self._read(client, "/v1/review/comment/list", {
                "review_id": review_id, "sort_dir": "DESC", "limit": 100, "offset": offset,
            })
            batch = payload.get("comments")
            if not isinstance(batch, list) or any(not isinstance(c, dict) for c in batch):
                raise WBApiError("Ozon API: некорректный список комментариев")
            comments.extend(batch)
            if len(batch) < 100:
                return comments
            next_offset = payload.get("offset")
            if isinstance(next_offset, bool) or not isinstance(next_offset, int) or next_offset <= offset or next_offset in seen_offsets:
                raise WBApiError("Ozon API: пагинация комментариев не продвигается")
            seen_offsets.add(offset)
            offset = next_offset
            await asyncio.sleep(0.25)
        raise WBApiError("Ozon API: слишком много страниц комментариев; загрузка не завершена")

    @staticmethod
    def owner_reply(comments):
        owners = [c for c in comments if c.get("is_owner") is True]
        if not owners:
            return "", ""
        # A published answer takes priority over later rejected attempts.
        owner = next((c for c in owners if c.get("is_published") is True), owners[0])
        status = "rejected" if owner.get("is_rejected") is True else "published" if owner.get("is_published") is True else "pending"
        return status, str(owner.get("text") or "")

    async def fetch_history(self):
        items, seen_ids, cursors, last_id = [], set(), set(), ""
        async with self._client() as client:
            for _ in range(10000):
                payload = await self._read(client, "/v2/review/list", {"status": "ALL", "sort_dir": "DESC", "limit": 100, "last_id": last_id})
                batch = payload.get("reviews")
                if not isinstance(batch, list) or type(payload.get("has_next")) is not bool:
                    raise WBApiError("Ozon API: неполный список отзывов")
                for raw in batch:
                    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
                        raise WBApiError("Ozon API: отзыв без идентификатора")
                    if raw["id"] in seen_ids:
                        continue
                    seen_ids.add(raw["id"])
                    # Processed is an operator workflow status, not proof of an answer.
                    comments = await self.comments(client, raw["id"]) if raw.get("comments_amount", 0) else []
                    status, reply = self.owner_reply(comments)
                    photos = None
                    if raw.get("photos_amount") or raw.get("videos_amount"):
                        detail = await self._read(client, "/v2/review/info", {"review_id": raw["id"]})
                        if detail.get("id") != raw["id"]:
                            raise WBApiError("Ozon API: детали не соответствуют отзыву")
                        photos = _review_photos(detail.get("photos", []))
                    try:
                        items.append(InboxItem(
                            id=f"ozon:{self.cabinet_id}:{raw['id']}", remote_id=raw["id"], cabinet_id=self.cabinet_id,
                            marketplace="ozon", item_type=ItemType.REVIEW, text=raw.get("text") or "", rating=raw.get("rating"),
                            product_id=raw.get("sku"), created_at=datetime.fromisoformat(raw["published_at"].replace("Z", "+00:00")),
                            order_status={"DELIVERED": OrderStatus.BUYOUT, "CANCELLED": OrderStatus.REJECTED}.get(raw.get("order_status"), OrderStatus.NOT_SPECIFIED),
                            has_photo=bool(raw.get("photos_amount")), has_video=bool(raw.get("videos_amount")),
                            review_photos=photos,
                            remote_reply_status=status, remote_reply_text=reply,
                        ))
                    except (ValueError, KeyError, TypeError) as exc:
                        raise WBApiError("Ozon API: некорректные данные отзыва; загрузка не завершена") from exc
                if not payload["has_next"]:
                    await self.enrich_products(client, items)
                    return items
                cursor = payload.get("last_id")
                if not batch or not isinstance(cursor, str) or not cursor or cursor == last_id or cursor in cursors:
                    raise WBApiError("Ozon API: пагинация отзывов не продвигается; загрузка не завершена")
                cursors.add(last_id)
                last_id = cursor
                await asyncio.sleep(0.25)
        raise WBApiError("Ozon API: слишком много страниц отзывов; загрузка не завершена")

    async def enrich_products(self, client, items):
        """Use this cabinet's actual Ozon catalog, never the WB nmID directory."""
        skus = list({str(item.product_id) for item in items if item.product_id})
        products = {}
        for start in range(0, len(skus), 1000):
            try:
                payload = await self._read(client, "/v3/product/info/list", {"sku": skus[start:start + 1000]})
                batch = payload.get("items")
                if not isinstance(batch, list) or any(not isinstance(p, dict) for p in batch):
                    raise WBApiError("Ozon API: некорректный каталог товаров")
            except WBApiError:
                self.warnings.append("Отзывы загружены, но каталог Ozon недоступен. Проверьте права API-ключа на товары или повторите загрузку позже; названия и артикулы могут отсутствовать.")
                break
            for product in batch:
                product_skus = [product.get("sku")] + [s.get("sku") for s in product.get("sources") or [] if isinstance(s, dict)]
                for sku in product_skus:
                    if sku:
                        products[str(sku)] = product
        for item in items:
            product = products.get(str(item.product_id), {})
            item.product_name = product.get("name") or None
            item.vendor_code = product.get("offer_id") or None

    async def publish(self, item, text):
        if item.marketplace != "ozon" or item.cabinet_id != self.cabinet_id or item.item_type != ItemType.REVIEW:
            raise WBApiError("Кабинет Ozon не соответствует отзыву")
        if not item.remote_id or item.id != f"ozon:{self.cabinet_id}:{item.remote_id}":
            raise WBApiError("Не найден исходный идентификатор отзыва Ozon")
        if item.remote_reply_status:
            raise WBApiError("У отзыва уже есть ответ продавца в Ozon. Проверьте его статус в кабинете.")
        async with self._client() as client:
            # Read before write catches replies added directly in Seller after the last sync.
            if self.owner_reply(await self.comments(client, item.remote_id))[0]:
                raise WBApiError("У отзыва уже есть ответ продавца в Ozon. Обновите список отзывов.")
            try:
                response = await client.post("/v1/review/comment/create", json={
                    "review_id": item.remote_id, "text": text, "mark_review_as_processed": True,
                })
            except httpx.RequestError as exc:
                raise WBDeliveryUncertain("Ozon не подтвердил отправку. Проверьте ответ в Ozon Seller; повторная отправка заблокирована.") from exc
            if response.status_code >= 500 or 300 <= response.status_code < 400:
                raise WBDeliveryUncertain("Ozon не подтвердил отправку. Проверьте ответ в Ozon Seller; повторная отправка заблокирована.")
            self._check_error(response)
            try:
                payload = response.json()
            except ValueError as exc:
                raise WBDeliveryUncertain("Ozon вернул неожиданный ответ на отправку. Проверьте Ozon Seller.") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("comment_id"), str) or not payload["comment_id"]:
                raise WBDeliveryUncertain("Ozon не вернул ID ответа. Проверьте Ozon Seller; повторная отправка заблокирована.")
            # comment_id confirms acceptance, not completion of Ozon moderation.
            return {"comment_id": payload["comment_id"], "moderation": "pending"}
