import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from app.services.cabinets import Cabinet
from app.services.transfer import common
from app.services.transfer.common import TransferError, find_values, norm
from app.services.transfer.service import TransferService
from app.services.transfer.mp_ozon import Ozon

ORIGINAL_ENSURE = Ozon.ensure_certificate
ORIGINAL_BIND = Ozon.bind_certificate
from app.storage import DraftStore

WB_CARD = {
    "nmID": 466345357, "subjectID": 180, "subjectName": "Джинсы", "vendorCode": "3140-D1", "brand": "Deemivis",
    "title": "Джинсы мужские прямые Турция", "description": "Джинсы мужские прямые deemivis.",
    "photos": [{"big": "https://basket/1.webp"}, {"big": "https://basket/2.webp"}],
    "dimensions": {"width": 30, "height": 3, "length": 40, "weightBrutto": 0.53},
    "characteristics": [{"id": 14177451, "name": "Страна производства", "value": ["Турция"]}, {"id": 14177449, "name": "Цвет", "value": ["синий"]},
                        {"id": 14177450, "name": "Состав", "value": ["хлопок", "эластан"]}, {"id": 16, "name": "Пол", "value": ["Мужской"]}],
    "sizes": [{"chrtID": 1, "techSize": "32 акц", "wbSize": "48", "skus": ["2000000000001"]},
              {"chrtID": 2, "techSize": "32", "wbSize": "48", "skus": ["2000000000002"]},
              {"chrtID": 3, "techSize": "34", "wbSize": "50", "skus": ["2000000000003"]}],
}
OZ_ATTRS = [
    {"id": 85, "name": "Бренд", "dictionary_id": 28732849, "is_required": True},
    {"id": 4180, "name": "Название", "type": "String", "is_required": False},
    {"id": 4191, "name": "Аннотация", "type": "String"},
    {"id": 9048, "name": "Название модели (для объединения в одну карточку)", "type": "String", "is_required": True},
    {"id": 10096, "name": "Цвет товара", "dictionary_id": 1, "is_collection": True, "is_required": True},
    {"id": 4389, "name": "Страна-изготовитель", "dictionary_id": 2, "is_collection": True},
    {"id": 4295, "name": "Российский размер", "dictionary_id": 3, "is_required": True},
    {"id": 9533, "name": "Размер производителя", "type": "String"},
    {"id": 22232, "name": "ТН ВЭД коды ЕАЭС", "dictionary_id": 4, "is_required": True},
    {"id": 8229, "name": "Тип", "dictionary_id": 5, "is_required": True},
]
OZ_DICT = {85: ["Deemivis", "Нет бренда"], 10096: ["синий", "черный"], 4389: ["Турция", "Китай"], 4295: ["48", "50", "52"],
           22232: ["6203423100 - Брюки и бриджи мужские или для мальчиков из денима, или джинсовой ткани"]}
WB_CHARCS = [{"charcID": 14177449, "name": "Цвет", "required": True, "charcType": 1, "maxCount": 3},
             {"charcID": 14177451, "name": "Страна производства", "required": False, "charcType": 1, "maxCount": 1},
             {"charcID": 54337, "name": "Размер", "required": False, "charcType": 4},
             {"charcID": 90, "name": "Длина изделия", "required": False, "charcType": 4, "unitName": "см"},
             {"charcID": 16, "name": "Пол", "required": True, "charcType": 1, "maxCount": 1}]
YM_PARAMS = [{"id": 1, "name": "Цвет товара", "type": "ENUM", "required": True, "values": [{"id": 11, "value": "синий"}]},
             {"id": 2, "name": "Размер", "type": "TEXT", "required": True},
             {"id": 3, "name": "Пол", "type": "ENUM", "required": True, "values": [{"id": 31, "value": "мужской"}]},
             {"id": 4, "name": "Вес", "type": "NUMERIC", "required": False, "unit": {"defaultUnitId": 9}}]


class Fake:
    """Маршрутизатор запросов к WB, Ozon и Маркету."""

    def __init__(self):
        self.calls, self.imported, self.wb_created = [], [], []

    def __call__(self, request: httpx.Request):
        url, path = str(request.url), request.url.path
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        j = lambda data, code=200: httpx.Response(code, json=data)           # noqa: E731
        # ---------------- WB
        if path == "/content/v2/get/cards/list":
            q = body["settings"]["filter"]["textSearch"]
            cards = [WB_CARD] if q in ("3140-D1", "466345357") else []
            cards += [{"nmID": 900, "vendorCode": v["vendorCode"]} for c in self.wb_created for v in c["variants"] if v["vendorCode"] == q]
            return j({"cards": cards})
        if path == "/api/v2/list/goods/filter":
            return j({"data": {"listGoods": [{"nmID": 466345357, "sizes": [{"techSizeName": "32", "price": 9000, "discountedPrice": 4500},
                                                                           {"techSizeName": "34", "price": 9000, "discountedPrice": 4500}]}]}})
        if path.startswith("/content/v2/object/charcs/"):
            return j({"data": WB_CHARCS})
        if path == "/content/v2/object/all":
            return j({"data": [{"subjectID": 180, "subjectName": "Джинсы", "parentName": "Одежда"}, {"subjectID": 181, "subjectName": "Джоггеры", "parentName": "Одежда"}]})
        if path == "/content/v2/barcodes":
            return j({"data": [f"20999{i:08d}" for i in range(body["count"])]})
        if path == "/content/v2/cards/upload":
            self.wb_created += body
            return j({"error": False, "data": None})
        if path in ("/content/v3/media/save", "/api/v2/upload/task", "/content/v2/cards/error/list"):
            return j({"data": {}, "error": False})
        # ---------------- Ozon
        if path == "/v1/description-category/tree":
            return j({"result": [{"category_name": "Одежда", "description_category_id": 200000933, "children": [
                {"type_id": 93080, "type_name": "Джинсы"}, {"type_id": 93144, "type_name": "Легинсы"}]}]})
        if path == "/v1/description-category/attribute":
            return j({"result": OZ_ATTRS})
        if path == "/v1/description-category/attribute/values/search":
            vals = OZ_DICT.get(body["attribute_id"], [])
            return j({"result": [{"id": 1000 + i, "value": v} for i, v in enumerate(vals) if norm(body["value"])[:4] in norm(v)]})
        if path == "/v3/product/import":
            self.imported += body["items"]
            return j({"result": {"task_id": 77}})
        if path == "/v1/product/import/info":
            return j({"result": {"items": [{"offer_id": i["offer_id"], "status": "imported", "product_id": 5000 + n, "errors": []} for n, i in enumerate(self.imported)]}})
        if path == "/v1/product/import/prices":
            return j({"result": [{"offer_id": p["offer_id"], "updated": True} for p in body["prices"]]})
        if path == "/v3/product/list":
            offers = ["OZ-1_48", "OZ-1_50", "OTHER"]
            if body["filter"].get("offer_id"):
                return j({"result": {"items": [{"offer_id": o} for o in offers if o in body["filter"]["offer_id"]]}})
            return j({"result": {"items": [{"offer_id": o} for o in offers], "last_id": ""}})
        if path == "/v3/product/info/list":
            return j({"items": [{"offer_id": o, "name": "Джинсы Ozon", "price": "5000", "old_price": "8000", "barcodes": [f"46{o[-2:]}"],
                                 "description_category_id": 200000933, "type_id": 93080, "id": 1} for o in body["offer_id"]]})
        if path == "/v4/product/info/attributes":
            return j({"result": [{"offer_id": o, "name": "Джинсы Ozon", "description_category_id": 200000933, "type_id": 93080,
                                  "depth": 400, "width": 300, "height": 30, "dimension_unit": "mm", "weight": 530, "weight_unit": "g",
                                  "primary_image": "https://oz/1.jpg", "images": ["https://oz/1.jpg", "https://oz/2.jpg"], "barcodes": ["4600"],
                                  "attributes": [{"id": 85, "values": [{"value": "Deemivis", "dictionary_value_id": 1000}]},
                                                 {"id": 4191, "values": [{"value": "Описание"}]}, {"id": 9048, "values": [{"value": "OZ-1"}]},
                                                 {"id": 10096, "values": [{"value": "синий", "dictionary_value_id": 1000}]},
                                                 {"id": 4295, "values": [{"value": o[-2:], "dictionary_value_id": 1001}]},
                                                 {"id": 9533, "values": [{"value": "W" + o[-2:]}]}]} for o in body["filter"]["offer_id"]], "last_id": ""})
        # ---------------- Маркет
        if "partner.market" in url:
            if path == "/v2/campaigns/555":
                return j({"campaign": {"id": 555, "business": {"id": 777}}})
            if path == "/v2/categories/tree":
                return j({"result": {"id": 1, "name": "Все товары", "children": [{"id": 10, "name": "Одежда", "children": [{"id": 100, "name": "Джинсы мужские"}]}]}})
            if path == "/v2/category/100/parameters":
                return j({"result": {"parameters": YM_PARAMS}})
            if path == "/v2/businesses/777/offer-mappings/update":
                return j({"status": "OK", "results": [{"offerId": m["offer"]["offerId"], "errors": [], "warnings": []} for m in body["offerMappings"]]})
        return j({"error": f"не замокано: {path}"}, 404)


def cab(cid, mp, token="t", client_id=""):
    return Cabinet(id=cid, name=cid, token=token, marketplace=mp, client_id=client_id)


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = DraftStore(f"sqlite:///{Path(self.temp.name) / 'db.sqlite3'}")
        self.fake = Fake()
        real = httpx.Client
        for p in (mock.patch.object(common.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(self.fake), timeout=5)),
                  mock.patch("time.sleep", lambda *_: None)):
            p.start()
            self.addCleanup(p.stop)
        self.cabs = [cab("wb1", "wildberries"), cab("wb2", "wildberries"), cab("oz", "ozon", client_id="123"), cab("ym", "yandex", client_id="555"),
                     cab("oz-nokey", "ozon", token="")]
        self.t = TransferService(self.store, lambda: self.cabs, Path(self.temp.name) / "transfer")
        folder = self.t.data_dir / "certificate"
        folder.mkdir(parents=True)
        (folder / "declaration.pdf").write_bytes(b"%PDF-1.4 test")
        self.ensure = mock.patch("app.services.transfer.service.Ozon.ensure_certificate", return_value="42").start()
        self.bind = mock.patch("app.services.transfer.service.Ozon.bind_certificate", return_value="42").start()
        self.addCleanup(mock.patch.stopall)

    def wait(self, run_id):
        import time as _t
        for _ in range(3000):
            j = self.t.get(run_id)
            if j["status"] != "running":
                return j
            _t.perf_counter()
            threading_yield()
        self.fail("задание не завершилось")

    def test_cabinets_and_seed(self):
        cl = {c["id"]: c for c in self.t.cabinet_list()}
        self.assertTrue(cl["wb1"]["ready"])
        self.assertEqual(cl["oz-nokey"]["reason"], "нет ключа API")
        s = self.t.settings()
        self.assertEqual(s["targets"]["ozon"]["price_multiplier"], 1.5)
        self.assertIn("Джинсы", s["targets"]["ozon"]["extras"])

    def test_wb_to_ozon(self):
        job = self.wait(self.t.start("wb1", "oz", ["3140-D1", "нет-такого"])["id"])
        items = {i["offer_id"] or i["status"]: i for i in job["items"]}
        self.assertEqual(items["error"]["message"], "артикул не найден в кабинете-источнике")
        self.assertEqual(sum(1 for i in job["items"] if i["status"] == "skipped"), 1)            # «32 акц»
        it = items["3140-D1-32"]
        self.assertEqual(it["status"], "ready", it["missing"])
        p = it["payload"]
        self.assertEqual((p["price"], p["old_price"], p["type_id"], p["depth"], p["weight"]), ("6750", "15000", 93080, 400, 530))
        attrs = {a["id"]: a["values"] for a in p["attributes"]}
        self.assertEqual(attrs[4295][0]["value"], "48")
        self.assertEqual(attrs[9048][0]["value"], "3140-D1")
        self.assertEqual(attrs[22232][0]["value"], "6203423100 - Брюки и бриджи мужские или для мальчиков из денима, или джинсовой ткани")           # из значений категории
        self.assertEqual(attrs[85][0]["value"], "Deemivis")
        self.t.upload(job["id"], None)
        job = self.wait(job["id"])
        self.assertEqual(sorted(i["offer_id"] for i in job["items"] if i["status"] == "uploaded"), ["3140-D1-32", "3140-D1-34"])
        self.assertEqual(len(self.fake.imported), 2)
        self.assertTrue(any(c[1] == "/v1/product/import/prices" for c in self.fake.calls))
        self.assertEqual(self.t.history()[0]["counts"]["uploaded"], 2)

    def test_certificate_is_automatic_and_reused_per_cabinet(self):
        job = self.wait(self.t.start("wb1", "oz", ["3140-D1"], auto=True)["id"])
        self.ensure.assert_called_once()
        self.assertEqual(self.bind.call_args.args[1], ["3140-D1-32", "3140-D1-34"])
        self.assertTrue(all(i.get("certificate_status") == "bound" for i in job["items"] if i["status"] == "uploaded"))
        self.t.bind_certificate(job["id"])
        self.assertEqual(self.bind.call_count, 1)
        self.wait(self.t.start("wb1", "oz", ["3140-D1"], auto=True)["id"])
        self.assertEqual(self.ensure.call_count, 1)
        self.cabs.append(cab("oz2", "ozon", client_id="456"))
        self.wait(self.t.start("wb1", "oz2", ["3140-D1"], auto=True)["id"])
        self.assertEqual(self.ensure.call_count, 2)

    def test_certificate_creation_error_blocks_product_import(self):
        self.ensure.side_effect = TransferError("Ozon не создал декларацию: NUMBER: bad number")
        job = self.wait(self.t.start("wb1", "oz", ["3140-D1"], auto=True)["id"])
        self.assertEqual(job["status"], "error")
        self.assertEqual(self.fake.imported, [])
        self.bind.assert_not_called()
        self.assertIn("bad number", str(job))

    def test_missing_certificate_blocks_even_forced_upload(self):
        Path(self.t.cert_files()[0]).unlink()
        job = self.wait(self.t.start("wb1", "oz", ["3140-D1"])["id"])
        self.t.upload(job["id"], None, force=True)
        job = self.wait(job["id"])
        self.assertEqual(job["status"], "error")
        self.assertEqual(self.fake.imported, [])
        self.ensure.assert_not_called()

    def test_failed_certificate_binding_can_retry_without_import(self):
        self.bind.side_effect = TransferError("Ozon пока не видит SKU")
        job = self.wait(self.t.start("wb1", "oz", ["3140-D1"], auto=True)["id"])
        self.assertEqual(len(self.fake.imported), 2)
        self.assertTrue(all(i.get("certificate_status") == "error" for i in job["items"] if i["status"] == "uploaded"))
        # Status survives history reload.
        self.t.jobs.clear()
        self.assertEqual(next(i for i in self.t.get(job["id"])["items"] if i["status"] == "uploaded")["certificate_status"], "error")
        self.bind.side_effect = None
        self.t.bind_certificate(job["id"])
        self.assertEqual(len(self.fake.imported), 2)
        self.ensure.assert_called_once()
        self.assertTrue(all(i.get("certificate_status") == "bound" for i in self.t.get(job["id"])["items"] if i["status"] == "uploaded"))

    def test_creation_v2_schema_and_incomplete_response(self):
        import base64
        adapter = Ozon(self.cabs[2], self.t.data_dir)
        adapter.post = mock.Mock(side_effect=[{"option": [{"name": "CERTIFICATE_COUNTRY", "required": True, "variants": [{"value": "KZ"}]}]}, {"params": []}, {"status": "COMPLETED", "certificate_id": 42, "params": [{"state": "VALID"}]}])
        try:
            self.assertEqual(ORIGINAL_ENSURE(adapter, self.t.settings()["certificate"], self.t.cert_files()), "42")
            path, body = adapter.post.call_args.args
            self.assertEqual(path, "/v2/product/certificate/create")
            self.assertEqual(body["params"]["certificate_country"], "RU")
            self.assertEqual(body["params"]["expired_date"], {"date": {"year": 2029, "month": 7, "day": 10}})
            self.assertEqual(base64.b64decode(body["params"]["files"][0]["file_content"]), b"%PDF-1.4 test")
            adapter.post = mock.Mock(side_effect=[{"option": []}, {"params": []}, {"status": "INCOMPLETE", "certificate_id": None, "params": [{"name": "NUMBER", "state": "INVALID", "error": "bad number"}]}])
            with self.assertRaisesRegex(TransferError, "bad number"):
                ORIGINAL_ENSURE(adapter, self.t.settings()["certificate"], self.t.cert_files())
        finally:
            adapter.close()

    def test_certificate_metadata_does_not_reject_nested_or_alternative_fields(self):
        adapter = Ozon(self.cabs[2], self.t.data_dir)
        metadata = [
            {"name": "INFINITE", "required": True},
            {"name": "EXPIRED_DATE", "required": True, "oneof": [
                {"name": "DATE", "required": True}, {"name": "INFINITE", "required": True}]},
            {"name": "FILES", "required": True, "fields": [
                {"name": "NAME", "required": True}, {"name": "FILE_CONTENT", "required": True}]},
            {"name": "DATE", "required": True, "fields": [
                {"name": "YEAR", "required": True}, {"name": "MONTH", "required": True},
                {"name": "DAY", "required": True}]},
            {"name": "NUMBER", "state": "INVALID", "error": "metadata is not create validation"},
        ]
        try:
            for option, params in [(metadata, []), ([], metadata), (metadata, metadata)]:
                with self.subTest(option=option, params=params):
                    adapter.post = mock.Mock(side_effect=[{"option": option}, {"params": params},
                        {"status": "COMPLETED", "certificate_id": 42, "params": [{"state": "VALID"}]}])
                    self.assertEqual(ORIGINAL_ENSURE(adapter, self.t.settings()["certificate"], self.t.cert_files()), "42")
                    self.assertEqual(adapter.post.call_count, 3)
                    payload = adapter.post.call_args.args[1]["params"]
                    self.assertEqual(payload["expired_date"], {"date": {"year": 2029, "month": 7, "day": 10}})
                    self.assertTrue(payload["files"][0]["file_content"])
                    self.assertNotIn("infinite", payload)
        finally:
            adapter.close()

    def test_certificate_create_validates_required_fields_and_values(self):
        adapter = Ozon(self.cabs[2], self.t.data_dir)
        try:
            for validation in [
                {"name": "SKUS", "required": True, "state": "INVALID", "error": "skus required"},
                {"name": "EXPIRED_DATE", "state": "INVALID"},
                {"name": "FILES", "state": "VALID", "error": "bad file"},
            ]:
                with self.subTest(validation=validation):
                    adapter.post = mock.Mock(side_effect=[{"option": []},
                        {"params": [{"name": "SKUS", "required": True}]},
                        {"status": "COMPLETED", "certificate_id": 42, "params": [validation]}])
                    with self.assertRaisesRegex(TransferError, validation.get("error") or "INVALID"):
                        ORIGINAL_ENSURE(adapter, self.t.settings()["certificate"], self.t.cert_files())
                    self.assertEqual(adapter.post.call_count, 3)
        finally:
            adapter.close()

    def test_changed_pdf_invalidates_cached_certificate(self):
        self.wait(self.t.start("wb1", "oz", ["3140-D1"], auto=True)["id"])
        Path(self.t.cert_files()[0]).write_bytes(b"%PDF-1.4 changed")
        self.wait(self.t.start("wb1", "oz", ["3140-D1"], auto=True)["id"])
        self.assertEqual(self.ensure.call_count, 2)

    def test_duplicate_certificate_read_only_discovery_and_pagination(self):
        adapter = Ozon(self.cabs[2], self.t.data_dir)
        cfg = self.t.settings()["certificate"]
        document = {"certificate_id": 42, "certificate_name": "Документ",
                    "certificate_number": cfg["number"], "type_code": "declaration",
                    "status_code": "approved", "accordance_type_code": "eaeu",
                    "issue_date": cfg["issue_date"] + "T00:00:00Z",
                    "expire_date": cfg["expire_date"] + "T00:00:00Z"}
        adapter.post = mock.Mock(side_effect=[{"option": []}, {"params": []},
            TransferError("400 FailedPrecondition: Сертификат с такими данными уже создан"),
            {"result": {"certificates": [{**document, "certificate_id": 7, "certificate_number": "other"}], "page_count": 2}},
            {"result": {"certificates": [document], "page_count": 2}}])
        try:
            self.assertEqual(ORIGINAL_ENSURE(adapter, cfg, self.t.cert_files()), "42")
            self.assertTrue(adapter.certificate_reused)
            calls = adapter.post.call_args_list
            self.assertEqual([c.args[0] for c in calls[3:]], ["/v1/product/certificate/list"] * 2)
            self.assertEqual(calls[-1].args[1], {"page": 2, "page_size": 100})
            self.assertEqual(sum(c.args[0].endswith("/create") for c in calls), 1)
        finally:
            adapter.close()

    def test_duplicate_certificate_does_not_guess_or_write(self):
        adapter = Ozon(self.cabs[2], self.t.data_dir)
        cfg = self.t.settings()["certificate"]
        document = {"certificate_id": 42, "certificate_number": cfg["number"],
                    "type_code": "declaration", "status_code": "approved",
                    "accordance_type_code": "EAEU",
                    "issue_date": cfg["issue_date"], "expire_date": cfg["expire_date"]}
        try:
            for rows in [[], [document, {**document, "certificate_id": 43}],
                         [{**document, "issue_date": "2020-01-01"}],
                         [{**document, "type_code": "certificate_of_conformity"}],
                         [{**document, "accordance_type_code": "NATIONAL"}],
                         [{**document, "status_code": "declined"}],
                         [{**document, "certificate_number": cfg["number"].replace("/", "-")}],
                         [{**document, "issue_date": None}]]:
                with self.subTest(rows=rows):
                    adapter.post = mock.Mock(return_value={"result": {"certificates": rows, "page_count": 1}})
                    with self.assertRaises(TransferError):
                        adapter.find_certificate(cfg)
                    self.assertTrue(all(c.args[0] == "/v1/product/certificate/list" for c in adapter.post.call_args_list))
            adapter.post = mock.Mock(return_value={"result": {"certificates": [document]}})
            with self.assertRaisesRegex(TransferError, "пагинация"):
                adapter.find_certificate(cfg)
            adapter.post = mock.Mock(side_effect=[
                {"result": {"certificates": [document], "page_count": 2}},
                {"result": {"certificates": [], "page_count": 1}}])
            with self.assertRaisesRegex(TransferError, "изменился"):
                adapter.find_certificate(cfg)
            adapter.post = mock.Mock(return_value={"result": {"certificates": [
                {**document, "certificate_number": "  " + cfg["number"].lower() + "  "}], "page_count": 1}})
            self.assertEqual(adapter.find_certificate(cfg), "42")
            adapter.post = mock.Mock(side_effect=[{"option": []}, {"params": []}, TransferError("permission denied")])
            with self.assertRaisesRegex(TransferError, "permission denied"):
                ORIGINAL_ENSURE(adapter, cfg, self.t.cert_files())
            self.assertEqual(adapter.post.call_count, 3)
        finally:
            adapter.close()

    def test_reused_certificate_warning_persists_with_cabinet_cache(self):
        calls = []
        def reused(adapter, *_):
            calls.append(adapter.cabinet.id)
            adapter.certificate_reused = True
            return "42"
        with mock.patch("app.services.transfer.service.Ozon.ensure_certificate", new=reused):
            for _ in range(2):
                job = self.wait(self.t.start("wb1", "oz", ["3140-D1"], auto=True)["id"])
                self.assertTrue(all("PDF не проверен" in i["certificate_message"] for i in job["items"] if i["status"] == "uploaded"))
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.t.settings()["certificate"]["cabinet_reused"]["oz"])

    def test_bind_uses_skus_and_rejects_missing_products(self):
        from app.services.transfer.mp_ozon import Ozon
        adapter = Ozon(self.cabs[2], self.t.data_dir)
        adapter.post = mock.Mock(side_effect=[{"items": [{"offer_id": "a", "id": 10, "sku": 22}]}, {"result": True}])
        try:
            ORIGINAL_BIND(adapter, {"certificate_id": "42"}, ["a"], [])
            self.assertEqual(adapter.post.call_args.args[1], {"certificate_id": 42, "skus": ["22"]})
            adapter.post = mock.Mock(return_value={"items": [{"offer_id": "a", "id": 10}]})
            with self.assertRaisesRegex(TransferError, "SKU"):
                ORIGINAL_BIND(adapter, {"certificate_id": "42"}, ["a"], [])
            self.assertEqual(adapter.post.call_count, 1)
        finally:
            adapter.close()

    def test_certificate_metadata_change_invalidates_ids(self):
        cfg = self.t.settings()
        cfg["certificate"]["cabinet_ids"] = {"oz": "42"}
        self.t.save_settings(cfg)
        self.t.update_settings({"certificate": {"number": "new"}})
        self.assertNotIn("cabinet_ids", self.t.settings()["certificate"])

    def test_automatic_certificate_is_only_for_wb_to_ozon(self):
        job = self.wait(self.t.start("wb1", "oz", ["3140-D1"])["id"])
        job["source_mp"] = "ozon"
        target = mock.Mock()
        target.upload.return_value = [{"offer_id": "3140-D1-32", "status": "ok", "message": "создан"}]
        Path(self.t.cert_files()[0]).unlink()
        self.t._upload(job, target, {}, job["items"], lambda _: None)
        target.ensure_certificate.assert_not_called()
        target.bind_certificate.assert_not_called()
        target.upload.assert_called_once()

    def test_source_marketplace_is_restored_from_history(self):
        job = self.wait(self.t.start("wb1", "oz", ["3140-D1"])["id"])
        self.t.jobs.clear()
        restored = self.t.get(job["id"])
        self.assertEqual(restored["source_mp"], "wildberries")
        Path(self.t.cert_files()[0]).unlink()
        self.t.upload(job["id"], None)
        restored = self.wait(job["id"])
        self.assertEqual(restored["status"], "error")
        self.assertEqual(self.fake.imported, [])

    def test_single_wb_size_has_ozon_suffix(self):
        with mock.patch.dict(WB_CARD, {"sizes": [WB_CARD["sizes"][1]]}):
            job = self.wait(self.t.start("wb1", "oz", ["3140-D1"])["id"])
        self.assertEqual([i["offer_id"] for i in job["items"]], ["3140-D1-32"])

    def test_pending_import_can_be_checked_and_bound_without_reimport(self):
        pending = [{"offer_id": f"3140-D1-{size}", "status": "pending", "message": "pending", "task_id": 77} for size in (32, 34)]
        with mock.patch.object(Ozon, "upload", return_value=pending) as upload:
            job = self.wait(self.t.start("wb1", "oz", ["3140-D1"], auto=True)["id"])
            self.assertEqual(upload.call_count, 1)
            self.bind.assert_not_called()
            ready = [{**item, "status": "ok", "message": "создан"} for item in pending]
            with mock.patch.object(Ozon, "refresh_import", return_value=ready):
                job = self.t.bind_certificate(job["id"])
            self.assertEqual(upload.call_count, 1)
        self.assertEqual(self.bind.call_args.args[1], ["3140-D1-32", "3140-D1-34"])
        self.assertTrue(all(i["status"] in ("uploaded", "skipped") for i in job["items"]))

    def test_missing_extra_auto_and_category(self):
        cfg = self.t.settings()
        cfg["targets"]["ozon"]["extras"] = {}
        self.t.save_settings(cfg)
        job = self.wait(self.t.start("wb1", "oz", ["3140-D1"], auto=True)["id"])
        it = next(i for i in job["items"] if i["offer_id"] == "3140-D1-32")
        self.assertEqual(it["status"], "missing")                       # авто-выгрузки нет, пока не хватает данных
        self.assertIn("ТН ВЭД коды ЕАЭС", it["missing"])
        self.assertEqual(self.fake.imported, [])
        self.t.set_extra("ozon", "Джинсы", "ТН ВЭД коды ЕАЭС", "6203423100")
        job = self.wait(self.t.start("wb1", "oz", ["3140-D1"], auto=True)["id"])
        self.assertTrue(all(i["status"] in ("uploaded", "skipped") for i in job["items"]), [i["status"] for i in job["items"]])
        self.t.set_category("ozon", "wildberries:Джинсы", {"id": "200000933:93144", "name": "Легинсы", "description_category_id": 200000933, "type_id": 93144})
        self.assertEqual(self.t.settings()["targets"]["ozon"]["categories"]["wildberries:Джинсы"]["name"], "Легинсы")

    def test_wb_to_wb_new_barcodes(self):
        job = self.wait(self.t.start("wb1", "wb2", ["3140-D1"])["id"])
        it = job["items"][0]
        self.assertEqual(it["status"], "ready", it["missing"])
        v = it["payload"]["variants"][0]
        self.assertEqual(it["payload"]["subjectID"], 180)
        self.assertEqual({c["id"] for c in v["characteristics"]}, {14177451, 14177449, 14177450, 16})
        self.assertEqual([s["techSize"] for s in v["sizes"]], ["32", "34"])
        self.assertEqual(v["sizes"][0]["price"], 9000)
        self.t.upload(job["id"], None)
        job = self.wait(job["id"])
        sent = self.fake.wb_created[0]["variants"][0]
        self.assertTrue(all(s["skus"][0].startswith("20999") for s in sent["sizes"]))
        self.assertEqual(job["items"][0]["status"], "uploaded", job["items"][0]["message"])
        self.assertTrue(any(c[1] == "/content/v3/media/save" for c in self.fake.calls))
        task = next(c[2] for c in self.fake.calls if c[1] == "/api/v2/upload/task")
        self.assertEqual(task["data"][0]["discount"], 50)

    def test_ozon_to_wb_and_wb_to_ym(self):
        job = self.wait(self.t.start("oz", "wb2", ["OZ-1"])["id"])
        it = job["items"][0]
        self.assertEqual(it["offer_id"], "OZ-1")
        v = it["payload"]["variants"][0]
        self.assertEqual([s["techSize"] for s in v["sizes"]], ["W48", "W50"])
        self.assertEqual([s["wbSize"] for s in v["sizes"]], ["48", "50"])
        chars = {c["id"]: c["value"] for c in v["characteristics"]}
        self.assertEqual(chars[14177449], ["синий"])
        self.assertIn("Пол", it["missing"])                                              # в Ozon-карточке пола нет
        self.assertEqual(v["dimensions"], {"length": 40, "width": 30, "height": 3, "weightBrutto": 0.53})

        job = self.wait(self.t.start("wb1", "ym", ["3140-D1"])["id"])
        it = next(i for i in job["items"] if i["offer_id"] == "3140-D1_34")
        self.assertEqual(it["status"], "ready", it["missing"])
        o = it["payload"]
        self.assertEqual(o["marketCategoryId"], 100)
        pv = {p["parameterId"]: p for p in o["parameterValues"]}
        self.assertEqual((pv[1]["valueId"], pv[2]["value"], pv[3]["valueId"]), (11, "34", 31))
        self.assertEqual(o["basicPrice"], {"value": 4500, "currencyId": "RUR", "discountBase": 9000})
        self.assertEqual(o["manufacturerCountries"], ["Турция"])
        self.t.upload(job["id"], None)
        job = self.wait(job["id"])
        self.assertTrue(all(i["status"] in ("uploaded", "skipped") for i in job["items"]))

    def test_guards(self):
        with self.assertRaises(TransferError):
            self.t.start("wb1", "wb1", ["x"])
        with self.assertRaises(TransferError):
            self.t.start("wb1", "oz-nokey", ["x"])
        with self.assertRaises(TransferError):
            self.t.start("wb1", "oz", ["  "])

    def test_find_values(self):
        chars = [{"name": "Страна производства", "values": ["Турция"]}, {"name": "Цвет", "values": ["синий"]}]
        self.assertEqual(find_values("Страна-изготовитель", chars), ["Турция"])
        self.assertEqual(find_values("Цвет товара", chars), ["синий"])
        self.assertIsNone(find_values("Сезон", chars))


def threading_yield():
    import threading
    threading.Event().wait(0.005)


if __name__ == "__main__":
    unittest.main()
