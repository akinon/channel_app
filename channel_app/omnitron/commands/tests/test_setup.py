from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from channel_app.omnitron.commands.setup import (
    BulkCreateOrUpdateCategoryAttributes,
    GetCategoryIds,
    GetLeafCategoryNodeIds,
    _LEAF_CATEGORY_PAGE_SIZE,
    _build_values_payload,
)


def _attr(name, value_count):
    return SimpleNamespace(
        name=name,
        remote_id=f"r-{name}",
        required=False,
        variant=False,
        allow_custom_value=False,
        values=[SimpleNamespace(name=f"{name}-{i}", remote_id=f"{name}v{i}")
                for i in range(value_count)],
    )


class BulkCreateOrUpdateCategoryAttributesChunkTest(TestCase):
    """Value-heavy categories must be split into small POSTs so the Omnitron
    web worker does not run out of memory (500)."""

    def _run(self, attributes):
        cmd = BulkCreateOrUpdateCategoryAttributes(integration=MagicMock())
        cmd.get_attribute_set_name = MagicMock(return_value="Set")
        integration_action = SimpleNamespace(object_id=1, remote_id="100")
        channel_category = SimpleNamespace(attributes=attributes)
        with patch("omnisdk.omnitron.endpoints."
                   "ChannelBulkCategoryAttributeEndpoint") as mock_ep:
            cmd.send((integration_action, channel_category))
        return mock_ep.return_value.create

    def test_default_limits_are_small(self):
        # Low defaults (env-overridable) keep each POST small.
        self.assertLessEqual(
            BulkCreateOrUpdateCategoryAttributes.MAX_ATTRIBUTES_PER_REQUEST, 50)
        self.assertLessEqual(
            BulkCreateOrUpdateCategoryAttributes.MAX_VALUES_PER_ATTRIBUTE, 100)

    def test_splits_by_attribute_count(self):
        # 25 attributes with MAX_ATTRIBUTES_PER_REQUEST=20 -> 2 POSTs.
        create = self._run([_attr(f"A{i}", 5) for i in range(25)])
        self.assertEqual(create.call_count, 2)
        for call in create.call_args_list:
            attrs = call.kwargs["item"]["attributes"]
            self.assertLessEqual(
                len(attrs),
                BulkCreateOrUpdateCategoryAttributes.MAX_ATTRIBUTES_PER_REQUEST)

    def test_splits_values_per_attribute(self):
        # A single attribute with 120 values and MAX_VALUES_PER_ATTRIBUTE=50
        # becomes 3 value chunks; no chunk exceeds the limit.
        create = self._run([_attr("Renk", 120)])
        seen_chunks = 0
        for call in create.call_args_list:
            for attr in call.kwargs["item"]["attributes"]:
                seen_chunks += 1
                self.assertLessEqual(
                    len(attr["values"]),
                    BulkCreateOrUpdateCategoryAttributes.MAX_VALUES_PER_ATTRIBUTE)
        self.assertEqual(seen_chunks, 3)

    def test_empty_category_returns_without_request(self):
        cmd = BulkCreateOrUpdateCategoryAttributes(integration=MagicMock())
        integration_action = SimpleNamespace(object_id=1, remote_id="100")
        cmd.update_category_node_version_date = MagicMock()
        result = cmd.send((integration_action, None))
        self.assertEqual(result, [integration_action])
        cmd.update_category_node_version_date.assert_called_once_with(
            integration_action)

    def test_zero_attribute_category_creates_attribute_set(self):
        # Boyner kategoride 0 attribute istese bile MAS + attribute_set_config
        # yazılmalı; aksi halde ürünler get_mapped_products'ta config bulamaz
        # (marketplace_attribute_set_config_100_1). Bulk endpoint attribute
        # payload'ı olmadan MAS oluşturmadığı için binding doğrudan yazılır.
        integration = MagicMock()
        integration.do_action.return_value = [SimpleNamespace(id=7)]
        cmd = BulkCreateOrUpdateCategoryAttributes(integration=integration)
        cmd.get_attribute_set_name = MagicMock(return_value="Şort")
        cmd.update_category_node_version_date = MagicMock()
        integration_action = SimpleNamespace(object_id=42, remote_id="3302071")
        channel_category = SimpleNamespace(name="Şort", attributes=[])

        with patch("omnisdk.omnitron.endpoints."
                   "ChannelBulkCategoryAttributeEndpoint") as mock_ep:
            result = cmd.send((integration_action, channel_category))

        # Bulk endpoint HİÇ çağrılmamalı (attribute yok).
        mock_ep.return_value.create.assert_not_called()
        # MAS + binding yazılmalı.
        keys = [c.kwargs.get("key") or c.args[0]
                for c in integration.do_action.call_args_list]
        self.assertIn("create_or_update_channel_attribute_set", keys)
        self.assertIn("get_or_create_channel_attribute_set_config", keys)
        cmd.update_category_node_version_date.assert_called_once_with(
            integration_action)
        self.assertEqual(result, [integration_action])


class GetLeafCategoryNodeIdsPagingTest(TestCase):
    """Leaf node listesi Omnitron'dan çekilirken tek sayfada çok büyük bir
    limit istenirse Omnitron web dev GET response'unu döndüremeyip bağlantıyı
    kesiyor (ChunkedEncodingError). Sayfa boyutu küçük olmalı; iterator
    kalan sayfaları toplayarak yine tüm node'ları döndürmeli."""

    def _send(self, first_page, pages, category_tree=5, root_path="000U"):
        cmd = GetLeafCategoryNodeIds(integration=SimpleNamespace(
            channel_id=372, channel=SimpleNamespace(category_tree=category_tree)))
        with patch("channel_app.omnitron.commands.setup."
                   "ChannelCategoryNodeEndpoint") as mock_ep, \
                patch("channel_app.omnitron.commands.setup."
                      "ChannelCategoryTreeEndpoint") as tree_ep:
            tree_ep.return_value.retrieve.return_value = SimpleNamespace(
                category_root={"pk": 1, "path": root_path})
            endpoint = mock_ep.return_value
            endpoint.list.return_value = first_page
            endpoint.iterator = pages
            result = cmd.send(validated_data=None)
        return result, endpoint, tree_ep

    def test_page_size_is_small(self):
        # 10000 gibi dev bir sayfa değil, makul bir sayfa boyutu.
        self.assertLessEqual(_LEAF_CATEGORY_PAGE_SIZE, 2000)

    def test_requests_leaf_nodes_with_small_page_limit(self):
        _, endpoint, _ = self._send([], [])
        params = endpoint.list.call_args.kwargs["params"]
        self.assertEqual(params["numchild"], 0)
        self.assertEqual(params["limit"], _LEAF_CATEGORY_PAGE_SIZE)

    def test_collects_all_pages_via_iterator(self):
        result, _, _ = self._send([1, 2, 3], [[4, 5], [6], []])
        # İlk sayfa + iterator sayfaları (boş sayfada durur).
        self.assertEqual(result, [1, 2, 3, 4, 5, 6])

    def test_filters_by_channel_category_tree_root_path(self):
        # category_nodes endpoint'i kanala göre filtrelemiyor; filtresiz istek
        # Omnitron'daki TÜM ağaçların yapraklarını döndürüyor (Damat: 29 ağaç,
        # 26.716 yaprak; kanalın kendi ağacı 223) ve worker OOM oluyordu.
        _, endpoint, tree_ep = self._send([], [], category_tree=766,
                                          root_path="000U")
        tree_ep.return_value.retrieve.assert_called_once_with(id=766)
        params = endpoint.list.call_args.kwargs["params"]
        self.assertEqual(params["path__startswith"], "000U")

    def test_no_category_tree_returns_empty_without_listing(self):
        result, endpoint, _ = self._send([1], [], category_tree=None)
        self.assertEqual(result, [])
        endpoint.list.assert_not_called()


def _val(name, remote_id):
    return SimpleNamespace(name=name, remote_id=remote_id)


class BuildValuesPayloadDedupeTest(TestCase):
    """Aynı value için farklı label'lı kayıtlar Omnitron'da (label,value,
    attribute) unique'ini çift satırla doldurup duplicate-key 500 üretiyor.
    Kaynağında önlemek için value başına tek label gönderilir."""

    def test_dedupes_same_value_keeps_first_label(self):
        vals = [_val("4-7 Yaş-US 1.5", "592"),
                _val("4-7 YAS-US 1.5", "592"),   # aynı value, farklı label
                _val("Soket", "947")]
        out = _build_values_payload(vals)
        self.assertEqual(len(out), 2)
        v592 = next(o for o in out if o["value"] == "592")
        self.assertEqual(v592["label"], "4-7 Yaş-US 1.5")  # ilk görülen korunur

    def test_distinct_values_preserved(self):
        out = _build_values_payload([_val("A", "1"), _val("B", "2"), _val("C", "3")])
        self.assertEqual({o["value"] for o in out}, {"1", "2", "3"})

    def test_payload_shape(self):
        out = _build_values_payload([_val("Ozzy Socks", "1023")])
        self.assertEqual(out, [{"label": "Ozzy Socks", "value": "1023",
                                "remote_id": "1023"}])

    def test_empty(self):
        self.assertEqual(_build_values_payload([]), [])


class CategorySendDedupeTest(TestCase):
    """send() çift-label value'yu Omnitron'a tek value olarak göndermeli."""

    def test_send_dedupes_double_label_value(self):
        cmd = BulkCreateOrUpdateCategoryAttributes(integration=MagicMock())
        cmd.get_attribute_set_name = MagicMock(return_value="Set")
        ia = SimpleNamespace(object_id=1, remote_id="100")
        attr = SimpleNamespace(
            name="Beden", remote_id="r-beden", required=True, variant=True,
            allow_custom_value=False,
            values=[_val("4-7 Yaş-US 1.5", "592"),
                    _val("4-7 YAS-US 1.5", "592"),   # duplicate value
                    _val("7-12 Yaş-Us 4", "223")])
        channel_category = SimpleNamespace(attributes=[attr])
        with patch("omnisdk.omnitron.endpoints."
                   "ChannelBulkCategoryAttributeEndpoint") as mock_ep:
            cmd.send((ia, channel_category))
            create = mock_ep.return_value.create
        sent_values = []
        for call in create.call_args_list:
            for a in call.kwargs["item"]["attributes"]:
                sent_values += [v["value"] for v in a["values"]]
        self.assertEqual(sent_values.count("592"), 1)   # çift değil
        self.assertEqual(sorted(set(sent_values)), ["223", "592"])


def _ia(object_id, version_date, remote_id=None):
    return SimpleNamespace(object_id=object_id, version_date=version_date,
                           remote_id=remote_id or f"r{object_id}")


class GetCategoryIdsPriorityTest(TestCase):
    """Attribute sync her koşuda sınırlı sayıda kategori işler. Eskiden tüm
    kategori IA'larından version_date'e göre en eski 200'ü alıp yaprak
    filtresini sonra uyguluyordu: ara node'lar (hiç işlenmez, version_date'i
    ilerlemez) pencereyi dolduruyor, config'i olmayan yeni yapraklara hiç sıra
    gelmiyordu (M&S kanal 201: ilk 200'ün 191'i ara node, 682 yaprak config'siz).
    Beklenen: sadece yapraklar; config'i olmayanlar önce, sonra en eski
    version_date."""

    def _run(self, ias, leaf_ids, configured_ids, limit=None):
        cmd = GetCategoryIds(integration=SimpleNamespace(
            channel_id=201, channel=SimpleNamespace(category_tree=5)))
        leaf_nodes = [SimpleNamespace(pk=pk) for pk in leaf_ids]
        configs = [SimpleNamespace(object_id=pk) for pk in configured_ids]
        with patch("channel_app.omnitron.commands.setup."
                   "ChannelIntegrationActionEndpoint") as ia_ep, \
                patch("channel_app.omnitron.commands.setup."
                      "ChannelAttributeSetConfigEndpoint") as cfg_ep, \
                patch.object(GetLeafCategoryNodeIds, "send", return_value=leaf_nodes):
            ia_ep.return_value.list.return_value = list(ias)
            ia_ep.return_value.iterator = []
            cfg_ep.return_value.list.return_value = configs
            cfg_ep.return_value.iterator = []
            if limit is not None:
                with patch.object(GetCategoryIds, "BATCH_SIZE", limit):
                    return cmd.send(validated_data=None)
            return cmd.send(validated_data=None)

    def test_intermediate_nodes_do_not_fill_the_window(self):
        ias = [_ia(i, "2024-11-15") for i in range(1, 6)] + [_ia(100, "2026-09-30")]
        result = self._run(ias, leaf_ids=[100], configured_ids=[], limit=3)
        self.assertEqual([ia.object_id for ia in result], [100])

    def test_unconfigured_leaves_come_first(self):
        ias = [_ia(1, "2024-11-15"), _ia(2, "2025-01-01"), _ia(3, "2026-09-30")]
        result = self._run(ias, leaf_ids=[1, 2, 3], configured_ids=[1, 2], limit=2)
        self.assertEqual([ia.object_id for ia in result], [3, 1])

    def test_configured_leaves_ordered_by_oldest_version_date(self):
        ias = [_ia(1, "2026-01-01"), _ia(2, "2025-01-01"), _ia(3, "2025-06-01")]
        result = self._run(ias, leaf_ids=[1, 2, 3], configured_ids=[1, 2, 3])
        self.assertEqual([ia.object_id for ia in result], [2, 3, 1])

    def test_ia_without_remote_id_is_skipped(self):
        ias = [_ia(1, "2025-01-01"), SimpleNamespace(object_id=2, version_date="2025-01-01", remote_id=None)]
        result = self._run(ias, leaf_ids=[1, 2], configured_ids=[])
        self.assertEqual([ia.object_id for ia in result], [1])

    def test_collects_all_ia_pages(self):
        cmd = GetCategoryIds(integration=SimpleNamespace(
            channel_id=201, channel=SimpleNamespace(category_tree=5)))
        with patch("channel_app.omnitron.commands.setup."
                   "ChannelIntegrationActionEndpoint") as ia_ep, \
                patch("channel_app.omnitron.commands.setup."
                      "ChannelAttributeSetConfigEndpoint") as cfg_ep, \
                patch.object(GetLeafCategoryNodeIds, "send",
                             return_value=[SimpleNamespace(pk=1), SimpleNamespace(pk=2)]):
            ia_ep.return_value.list.return_value = [_ia(1, "2025-01-01")]
            ia_ep.return_value.iterator = [[_ia(2, "2025-01-02")], []]
            cfg_ep.return_value.list.return_value = []
            cfg_ep.return_value.iterator = []
            result = cmd.send(validated_data=None)
        self.assertEqual(sorted(ia.object_id for ia in result), [1, 2])
        params = ia_ep.return_value.list.call_args.kwargs["params"]
        self.assertEqual(params["content_type_name"], "categorynode")
        cfg_params = cfg_ep.return_value.list.call_args.kwargs["params"]
        self.assertEqual(cfg_params["content_type__model"], "categorynode")
