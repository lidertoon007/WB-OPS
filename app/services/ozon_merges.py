"""Ozon model attribute management; a submitted task does not prove a storefront merge."""
import threading
import uuid
import time
import io
from openpyxl import Workbook, load_workbook
import httpx
from app.services.transfer.mp_ozon import Ozon
from app.services.transfer.common import TransferError


class OzonMerges:
    def __init__(self, cabinets, cache_dir):
        self.cabinets, self.cache_dir = cabinets, cache_dir
        self.lock = threading.Lock()
        self.previews = {}
        self.active_cabinets = set()

    def accounts(self):
        return {c.id: c for c in self.cabinets() if c.marketplace == "ozon" and c.enabled and c.client_id and c.token}

    def cards(self, cabinet_id):
        cab = self.accounts().get(cabinet_id)
        if not cab:
            raise TransferError("Выберите доступный кабинет Ozon")
        api = Ozon(cab, self.cache_dir)
        try:
            rows, last, seen = [], "", set()
            schemas, expected, offer_ids = {}, None, set()
            while True:
                data = api.post("/v4/product/info/attributes", {"filter": {"visibility": "ALL"}, "limit": 100, "last_id": last})
                total = data.get("total")
                items = data.get("result") or []
                if type(total) is not int or total < 0 or (expected is not None and expected != total):
                    raise TransferError("Ozon не подтвердил стабильное общее число товаров; обновите список")
                expected = total
                for item in items:
                    offer = item.get("offer_id")
                    if not offer or offer in offer_ids:
                        raise TransferError("Ozon вернул повторные товары; список неполон")
                    offer_ids.add(offer)
                for item in data.get("result") or []:
                    attrs = {a["id"]: a.get("values") or [] for a in item.get("attributes") or []}
                    def value(aid):
                        return " / ".join(str(v.get("value") or "") for v in attrs.get(aid, []))
                    category, product_type = item.get("description_category_id"), item.get("type_id")
                    key = (category, product_type)
                    if key not in schemas:
                        schemas[key] = api.attributes(category, product_type) if category and product_type else []
                    definitions = {a["id"]: a for a in schemas[key]}
                    model_id = self.model_attribute(schemas[key])
                    brand_id = next((aid for aid in (31, 85) if aid in definitions and aid in attrs), None)
                    rows.append({"offer_id": item["offer_id"], "product_id": item.get("id"), "title": item.get("name", ""),
                                 "category_id": item.get("description_category_id"), "type_id": item.get("type_id"),
                                 "brand": value(brand_id), "brand_attribute_id": brand_id, "model_attribute_id": model_id,
                                 "model": value(model_id), "model_values": attrs.get(model_id, [])})
                if len(rows) == expected:
                    break
                cursor = data.get("last_id") or ""
                if len(rows) > expected or not items or len(items) < 100 or not cursor:
                    raise TransferError("Ozon вернул неполные атрибуты товаров; обновите список")
                if cursor in seen:
                    raise TransferError("Ozon повторил курсор; список неполон")
                seen.add(cursor)
                last = cursor
            return {"cards": rows, "cabinet_id": cabinet_id}
        finally:
            api.close()

    @staticmethod
    def model_attribute(definitions):
        # 23079 is a separate model property, never a grouping key.
        for aid in (8292, 9048):
            definition = next((a for a in definitions if a.get("id") == aid), None)
            if definition and definition.get("type") == "String" and not any(definition.get(k) for k in ("dictionary_id", "is_collection", "attribute_complex_id")):
                name = str(definition.get("name") or "").lower().replace("ё", "е")
                if (aid == 8292 and "объедин" in name and "карточ" in name) or (aid == 9048 and "модел" in name):
                    return aid
        return None

    def preview(self, cabinet_id, offers, model):
        if not isinstance(offers, list) or not 2 <= len(offers) <= 100 or any(not isinstance(x, str) or not x for x in offers) or len(set(offers)) != len(offers):
            raise TransferError("Выберите от 2 до 100 разных товаров")
        if not isinstance(model, str) or not model.strip() or len(model) > 256:
            raise TransferError("Укажите модель длиной от 1 до 256 символов")
        rows = {r["offer_id"]: r for r in self.cards(cabinet_id)["cards"]}
        if any(o not in rows for o in offers):
            raise TransferError("Товар не найден в кабинете; обновите список")
        chosen = [rows[o] for o in offers]
        first = chosen[0]
        if not first["category_id"] or not first["type_id"] or not first["brand"] or any((r["category_id"], r["type_id"], r["brand"]) != (first["category_id"], first["type_id"], first["brand"]) for r in chosen):
            raise TransferError("Нужны товары одного бренда, категории и типа с заполненными данными")
        cab = self.accounts()[cabinet_id]
        api = Ozon(cab, self.cache_dir)
        try:
            definitions = api.attributes(first["category_id"], first["type_id"])
            model_id = self.model_attribute(definitions)
            if not model_id or any(r.get("model_attribute_id") != model_id for r in chosen):
                raise TransferError("Категория не подтверждает текстовый атрибут объединения 8292/9048; обновите товары")
        finally:
            api.close()
        value = model.strip()
        affected = [r for r in rows.values() if r["offer_id"] not in offers and r["model"] == value and (r["category_id"], r["type_id"], r["brand"]) == (first["category_id"], first["type_id"], first["brand"])]
        token = uuid.uuid4().hex
        with self.lock:
            self.previews = {k: v for k, v in self.previews.items() if time.time() - v["at"] < 600}
            self.previews[token] = {"at": time.time(), "cabinet_id": cabinet_id, "cards": chosen, "model": value, "model_attribute_id": model_id, "existing_members": affected}
        return {"preview_id": token, "cards": chosen, "model": value, "model_attribute_id": model_id, "existing_members": affected}

    @staticmethod
    def _target_members(rows, chosen, model):
        offers = {r["offer_id"] for r in chosen}
        first = chosen[0]
        key = (first["category_id"], first["type_id"], first["brand"])
        return sorted((r for r in rows if r["offer_id"] not in offers and r["model"] == model and
                       (r["category_id"], r["type_id"], r["brand"]) == key), key=lambda r: r["offer_id"])

    def apply(self, token):
        with self.lock:
            preview = self.previews.get(token) if isinstance(token, str) else None
            if not preview or time.time() - preview["at"] > 600:
                raise TransferError("Предпросмотр истёк или уже использован; подготовьте заново")
            cabinet_id = preview["cabinet_id"]
            if cabinet_id in self.active_cabinets:
                raise TransferError("В этом кабинете уже выполняется отправка; дождитесь результата")
            self.active_cabinets.add(cabinet_id)
            self.previews.pop(token)
        try:
            return self._apply(preview)
        finally:
            with self.lock:
                self.active_cabinets.discard(cabinet_id)

    def _apply(self, preview):
        fresh = {r["offer_id"]: r for r in self.cards(preview["cabinet_id"])["cards"]}
        if any(fresh.get(r["offer_id"]) != r for r in preview["cards"]):
            raise TransferError("Карточки изменились; подготовьте предпросмотр заново")
        target = self._target_members(fresh.values(), preview["cards"], preview["model"])
        baseline = sorted(preview["existing_members"], key=lambda r: r["offer_id"])
        if target != baseline:
            raise TransferError("Состав товаров с целевой моделью изменился; подготовьте предпросмотр заново")
        cab = self.accounts().get(preview["cabinet_id"])
        if not cab:
            raise TransferError("Кабинет отключён")
        payload = {"items": [{"offer_id": r["offer_id"], "attributes": [{"id": r["model_attribute_id"], "complex_id": 0, "values": [{"value": preview["model"]}]}]} for r in preview["cards"]]}
        # A mutation must never be automatically retried after a timeout or an ambiguous response.
        try:
            with httpx.Client(timeout=90) as client:
                response = client.post("https://api-seller.ozon.ru/v1/product/attributes/update", json=payload, headers={"Client-Id": str(cab.client_id), "Api-Key": cab.token})
        except httpx.HTTPError:
            raise TransferError("Статус запроса неизвестен. Проверьте товары в Ozon Seller перед повтором")
        if response.status_code >= 500:
            raise TransferError("Статус запроса неизвестен после ошибки Ozon; проверьте товары в Ozon Seller перед повтором")
        if response.status_code >= 400:
            raise TransferError(f"Ozon отклонил запрос (HTTP {response.status_code}); проверьте товары в Ozon Seller")
        try:
            task = response.json().get("task_id")
        except (ValueError, AttributeError):
            task = None
        if not task:
            raise TransferError("Статус неизвестен: Ozon не вернул task_id; проверьте Ozon Seller")
        return {"task_id": task, "cabinet_id": cab.id, "message": "Задача принята Ozon и может ещё обрабатываться. До её завершения не отправляйте повторную правку этих товаров. Это не подтверждение объединения: проверьте модерацию и различающиеся характеристики."}

    def status(self, cabinet_id, task_id):
        cab = self.accounts().get(cabinet_id)
        if not cab or type(task_id) is not int or task_id <= 0:
            raise TransferError("Неверный кабинет или task_id")
        api = Ozon(cab, self.cache_dir)
        try:
            return api.post("/v1/product/import/info", {"task_id": task_id})
        finally:
            api.close()

    def export_excel(self, cabinet_id):
        book = Workbook()
        sheet = book.active
        sheet.title = "Ozon"
        sheet.append(["Артикул", "Название", "Бренд", "Категория", "Тип", "Текущая модель", "Новая модель"])
        for row in self.cards(cabinet_id)["cards"]:
            sheet.append([row["offer_id"], row["title"], row["brand"], row["category_id"], row["type_id"], row["model"], ""])
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
        out = io.BytesIO()
        book.save(out)
        return out.getvalue()

    def preview_excel(self, cabinet_id, content):
        if len(content) > 5 * 1024 * 1024:
            raise TransferError("Файл превышает 5 МБ")
        try:
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
        except Exception:
            raise TransferError("Не удалось прочитать Excel .xlsx")
        groups, assigned = {}, set()
        try:
            sheet = book.active
            iterator = sheet.iter_rows()
            header = [c.value for c in next(iterator, [])]
            if header != ["Артикул", "Название", "Бренд", "Категория", "Тип", "Текущая модель", "Новая модель"]:
                raise TransferError("Используйте экспорт Ozon и заполните колонку «Новая модель»")
            for number, cells in enumerate(iterator, 2):
                if number > 10001:
                    raise TransferError("В файле более 10000 строк")
                values = [c.value for c in cells]
                model = values[6] if len(values) > 6 else None
                if model is None or not str(model).strip():
                    continue
                if any(c.data_type == "f" for c in cells):
                    raise TransferError(f"Строка {number}: формулы не разрешены")
                offer = str(values[0] or "").strip()
                if not offer or offer in assigned or not isinstance(model, str):
                    raise TransferError(f"Строка {number}: пустой/повторный артикул или модель не текст")
                assigned.add(offer)
                groups.setdefault(model.strip(), []).append(offer)
            if not groups or len(groups) > 30:
                raise TransferError("Заполните от 1 до 30 групп новой модели")
            # All groups must pass before any confirmation is shown. No product changes here.
            return {"groups": [self.preview(cabinet_id, offers, model) for model, offers in groups.items()]}
        finally:
            book.close()
