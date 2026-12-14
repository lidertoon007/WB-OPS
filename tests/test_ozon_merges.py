import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock
from app.services.ozon_merges import OzonMerges
from app.services.transfer.common import TransferError

class OzonMergeTests(unittest.TestCase):
    def setUp(self):
        self.cab = SimpleNamespace(id="c", name="Cab", marketplace="ozon", enabled=True, token="fake", client_id="1")
        self.service = OzonMerges(lambda: [self.cab], Path("."))
        self.rows = [{"offer_id": x, "product_id": n, "title": x, "category_id": 2, "type_id": 3, "brand": "Brand", "model_attribute_id":9048, "brand_attribute_id":85, "model": "old", "model_values": [{"value": "old"}]} for n,x in enumerate(["a", "b"],1)]
        self.cards = patch.object(self.service, "cards", return_value={"cards": self.rows})
        self.cards.start()
        self.api = patch("app.services.ozon_merges.Ozon")
        self.fake = self.api.start().return_value
        self.fake.attributes.return_value = [{"id":9048,"type":"String","name":"Название модели (для объединения в одну карточку)","dictionary_id":0,"is_collection":False}]
    def tearDown(self):
        self.cards.stop(); self.api.stop()
    def test_reject_mixed_brand_and_missing_attribute(self):
        self.rows[1]["brand"]="Other"
        with self.assertRaises(TransferError): self.service.preview("c",["a","b"],"new")
        self.rows[1]["brand"]="Brand";self.fake.attributes.return_value=[]
        with self.assertRaises(TransferError): self.service.preview("c",["a","b"],"new")
    def test_change_only_model_once(self):
        p=self.service.preview("c",["a","b"],"new")
        with patch("app.services.ozon_merges.httpx.Client") as client:
            post=client.return_value.__enter__.return_value.post
            post.return_value.status_code=200;post.return_value.json.return_value={"task_id":42}
            self.assertEqual(self.service.apply(p["preview_id"])["task_id"],42)
            body=post.call_args.kwargs["json"]
            self.assertEqual(body,{"items":[{"offer_id":x,"attributes":[{"id":9048,"complex_id":0,"values":[{"value":"new"}]}]} for x in ["a","b"]]})
            with self.assertRaises(TransferError):self.service.apply(p["preview_id"])
            self.assertEqual(post.call_count,1)
    def test_changed_card_rejected(self):
        p=self.service.preview("c",["a","b"],"new")
        # API returns new objects; mimic a concurrent change rather than mutate baseline.
        self.service.cards.return_value={"cards":[dict(self.rows[0],model="changed"),self.rows[1]]}
        with self.assertRaises(TransferError):self.service.apply(p["preview_id"])
    def test_excel_roundtrip_and_formula_rejection(self):
        import io
        from openpyxl import load_workbook
        content=self.service.export_excel("c")
        book=load_workbook(io.BytesIO(content))
        for row in (2,3):book.active.cell(row,7,"new")
        out=io.BytesIO();book.save(out)
        result=self.service.preview_excel("c",out.getvalue())
        self.assertEqual(len(result["groups"]),1)
        self.assertEqual([c["offer_id"] for c in result["groups"][0]["cards"]],["a","b"])
        book.active.cell(2,7,'="new"');out=io.BytesIO();book.save(out)
        with self.assertRaises(TransferError):self.service.preview_excel("c",out.getvalue())
    def test_target_members_change_rejected(self):
        p=self.service.preview("c",["a","b"],"new")
        other=dict(self.rows[0],offer_id="third",model="new")
        self.service.cards.return_value={"cards":self.rows+[other]}
        with self.assertRaisesRegex(TransferError,"целевой моделью"):
            self.service.apply(p["preview_id"])
        self.assertFalse(self.service.active_cabinets)

    def test_concurrent_submission_same_cabinet_rejected(self):
        import threading
        first=self.service.preview("c",["a","b"],"new")
        second=self.service.preview("c",["a","b"],"new")
        entered, release=threading.Event(),threading.Event()
        errors=[]
        def blocking_apply(preview):
            entered.set()
            if not release.wait(3): raise AssertionError("thread did not release")
            return {"task_id":1}
        def worker():
            try:self.service.apply(first["preview_id"])
            except Exception as exc:errors.append(exc)
        with patch.object(self.service,"_apply",side_effect=blocking_apply) as apply:
            thread=threading.Thread(target=worker);thread.start()
            try:
                self.assertTrue(entered.wait(3))
                with self.assertRaisesRegex(TransferError,"уже выполняется"):
                    self.service.apply(second["preview_id"])
            finally:
                release.set();thread.join(3)
            self.assertFalse(thread.is_alive());self.assertEqual(errors,[])
            self.assertEqual(apply.call_count,1)
        self.assertFalse(self.service.active_cabinets)
        self.assertIn(second["preview_id"],self.service.previews)

    def test_clothing_schema_prefers_grouping_over_model(self):
        definitions=[{"id":23079,"name":"Модель"},{"id":8292,"type":"String","name":"Объединить на одной карточке","dictionary_id":0,"attribute_complex_id":0}, {"id":9048,"type":"String","name":"Название модели"}]
        self.assertEqual(self.service.model_attribute(definitions),8292)
        self.assertIsNone(self.service.model_attribute([definitions[0]]))
        self.fake.attributes.return_value=definitions
        for row in self.rows:row.update(model_attribute_id=8292,brand_attribute_id=31)
        p=self.service.preview("c",["a","b"],"new")
        with patch("app.services.ozon_merges.httpx.Client") as client:
            post=client.return_value.__enter__.return_value.post
            post.return_value.status_code=200;post.return_value.json.return_value={"task_id":42}
            self.service.apply(p["preview_id"])
            self.assertTrue(all(i["attributes"][0]["id"]==8292 for i in post.call_args.kwargs["json"]["items"]))

    def test_cards_read_clothing_attributes_using_schema(self):
        self.cards.stop()
        self.fake.attributes.return_value=[{"id":31,"name":"Бренд в одежде и обуви"},{"id":8292,"name":"Объединить на одной карточке","type":"String","attribute_complex_id":0},{"id":23079,"name":"Модель"}]
        attr_response={"result":[{"id":1,"offer_id":"a","description_category_id":2,"type_id":3,"attributes_with_defaults":[31,8292],"attributes":[{"id":31,"values":[{"value":"Brand","dictionary_value_id":20}]},{"id":8292,"values":[{"value":"Group"}]},{"id":23079,"values":[{"value":"Not a group"}]}]}],"last_id":"end", "total":1}
        self.fake.post.return_value=attr_response
        result=self.service.cards("c")["cards"][0]
        self.assertEqual((result["brand"],result["model"],result["model_attribute_id"]),("Brand","Group",8292))
        self.fake.attributes.assert_called_with(2,3)

    def test_pagination_stops_at_total_with_nonempty_last_cursor(self):
        self.cards.stop()
        first=[{"offer_id":"a"+str(i),"attributes":[]} for i in range(100)]
        self.fake.post.side_effect=[{"result":first,"total":186,"last_id":"p2"}, {"result":[{"offer_id":"b"+str(i),"attributes":[]} for i in range(86)],"total":186,"last_id":"end"}]
        self.assertEqual(len(self.service.cards("c")["cards"]),186)
        self.assertEqual(self.fake.post.call_count,2)

    def test_incomplete_attribute_page_rejected(self):
        self.cards.stop()
        self.fake.post.return_value={"result":[{"offer_id":"a"}],"total":2,"last_id":"end"}
        with self.assertRaisesRegex(TransferError,"неполные"):
            self.service.cards("c")

    def test_timeout_not_retried(self):
        import httpx
        p=self.service.preview("c",["a","b"],"new")
        with patch("app.services.ozon_merges.httpx.Client") as client:
            post=client.return_value.__enter__.return_value.post;post.side_effect=httpx.ReadTimeout("timeout")
            with self.assertRaises(TransferError):self.service.apply(p["preview_id"])
            self.assertEqual(post.call_count,1)

if __name__ == "__main__":unittest.main()
