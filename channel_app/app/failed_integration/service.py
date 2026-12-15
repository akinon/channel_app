from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from channel_app.core import settings
from channel_app.core.settings import OmnitronIntegration


_CONTENT_TYPE_CACHE: Dict[int, str] = {}


def _ok_json(resp) -> Any:
    resp.raise_for_status()
    return resp.json()


def _raise_omnitron_error(resp, action: str) -> None:
    """Omnitron'dan dönen 4xx hatasını anlamlı HTTPException'a çevirir."""
    try:
        detail = resp.json()
    except Exception:
        detail = resp.text
    raise HTTPException(
        status_code=resp.status_code if 400 <= resp.status_code < 500 else 502,
        detail={"action": action, "omnitron": detail},
    )


class FailedIntegrationService:
    """
    boyner/channel_app_template tarafında mount edildiğinde Omnitron'daki
    FailedIntegration kayıtlarını yönetir: list + enrichment, delete, conf edit.

    `OmnitronIntegration` context manager'ı `create_batch=False` ile kullanılır
    çünkü bu salt-okuma/yönetim endpoint'leri batch request oluşturmaya
    ihtiyaç duymaz.
    """

    LIST_MAX_LIMIT = 200

    def __init__(self):
        channel_id = settings.OMNITRON_CHANNEL_ID
        if channel_id is None:
            raise RuntimeError("OMNITRON_CHANNEL_ID env variable is not set")
        self.channel_id = int(channel_id)

    def _content_types(self, api) -> Dict[int, str]:
        if _CONTENT_TYPE_CACHE:
            return _CONTENT_TYPE_CACHE
        page = 1
        while True:
            data = _ok_json(api.session.get(
                f"{api.base_url}content_types/",
                params={"page": page, "limit": 200},
            ))
            entries = data.get("results") if isinstance(data, dict) else data
            for ct in entries or []:
                _CONTENT_TYPE_CACHE[ct["id"]] = ct.get("model")
            if not (isinstance(data, dict) and data.get("next")):
                break
            page += 1
        return _CONTENT_TYPE_CACHE

    # Kullanıcıya "Ürün" gösterirken arkada kapsadığımız Django model adları.
    PRODUCT_GROUP_MODELS = ("product", "productprice", "productstock")

    def _fetch_entities(self, api, endpoint: str, pks: List[int]) -> Dict[int, dict]:
        if not pks:
            return {}
        data = _ok_json(api.session.get(
            f"{api.base_url}{endpoint}/",
            params={"pk__in": ",".join(str(p) for p in pks), "limit": len(pks)},
        ))
        entries = data.get("results") if isinstance(data, dict) else data
        out: Dict[int, dict] = {}
        for entry in entries or []:
            pk = entry.get("pk") or entry.get("id")
            if pk is not None:
                out[int(pk)] = entry
        return out

    def _fetch_list(self, api, endpoint: str, params: Dict[str, Any]) -> List[dict]:
        data = _ok_json(api.session.get(
            f"{api.base_url}{endpoint}/",
            params=params,
        ))
        entries = data.get("results") if isinstance(data, dict) else data
        return entries or []

    def _resolve_search(
        self,
        api,
        q: str,
        content_type: Optional[str],
    ) -> Dict[str, List[int]]:
        """
        SKU / sipariş no araması → her content_type için object_id listesi.
        - q boş/None ise None döner (arama yapılmamış, filter uygulanmaz).
        - q dolu ama eşleşme yoksa boş listeler içeren dict döner (aramada
          hiçbir şey bulunamadı → total=0).
        """
        q = (q or "").strip()
        if not q:
            return None

        if content_type == "order":
            orders = self._fetch_list(
                api, "orders", {"number": q, "limit": 50}
            )
            return {"order": [int(o["pk"]) for o in orders if o.get("pk")]}

        # Ürün tarafı: SKU → Product + ProductPrice + ProductStock eşleşmeleri.
        # ProductPrice/ProductStock RelatedFilter(`product`) sunduğu için
        # `product__sku` nested lookup ile tek çağrıda eşleşen kayıtları alırız.
        products = self._fetch_list(
            api, "products", {"sku": q, "limit": 50}
        )
        prices = self._fetch_list(
            api,
            f"channel/{self.channel_id}/product_prices",
            {"product__sku": q, "limit": 500},
        )
        stocks = self._fetch_list(
            api,
            f"channel/{self.channel_id}/product_stocks",
            {"product__sku": q, "limit": 500},
        )
        return {
            "product": [int(p["pk"]) for p in products if p.get("pk")],
            "productprice": [int(pr["pk"]) for pr in prices if pr.get("pk")],
            "productstock": [int(st["pk"]) for st in stocks if st.get("pk")],
        }

    def _fetch_batch_request_ids(
        self, api, raw_items: List[dict]
    ) -> Dict[int, str]:
        """
        IntegrationAction.pk → local_batch_id (UUID) eşlemesi.

        IntegrationAction endpoint `pk__in` desteklemediği için
        (content_type, object_id__in) filtreleriyle sorguluyoruz —
        her content_type için tek call.
        """
        ct_to_obj_ids: Dict[int, set] = {}
        for it in raw_items:
            ct = it.get("content_type")
            obj = it.get("object_id")
            if ct is not None and obj is not None:
                ct_to_obj_ids.setdefault(int(ct), set()).add(int(obj))

        ia_by_pk: Dict[int, dict] = {}
        for ct_id, obj_ids in ct_to_obj_ids.items():
            if not obj_ids:
                continue
            entries = self._fetch_list(
                api,
                f"channel/{self.channel_id}/integration_actions",
                {
                    "content_type": ct_id,
                    "object_id__in": ",".join(str(o) for o in obj_ids),
                    "limit": max(len(obj_ids) * 3, 50),
                },
            )
            for a in entries:
                pk = a.get("pk")
                if pk is not None:
                    ia_by_pk[int(pk)] = a

        out: Dict[int, str] = {}
        for pk, a in ia_by_pk.items():
            batch_id = a.get("local_batch_id")
            if batch_id:
                out[pk] = str(batch_id)
        return out

    def list(
        self,
        filters: Dict[str, Any],
        limit: int,
        offset: int,
    ) -> Dict[str, Any]:
        with OmnitronIntegration(create_batch=False) as omnitron:
            api = omnitron.api
            ct_map = self._content_types(api)
            reverse_ct = {v: k for k, v in ct_map.items() if v}

            base_params: Dict[str, Any] = {}
            if filters.get("reason_type"):
                base_params["reason_type"] = filters["reason_type"]
            is_active = filters.get("is_active")
            if is_active is not None:
                base_params["is_active"] = str(bool(is_active)).lower()

            # Tip filter: kullanıcıya "Ürün" diyoruz ama arkada product +
            # productprice + productstock modelleri dahil. Omnitron
            # FailedIntegrationFilter `content_type__in` desteklemediği
            # için her content_type için ayrı call.
            requested_ct = filters.get("content_type")
            group_models: List[str]
            if requested_ct == "product":
                group_models = list(self.PRODUCT_GROUP_MODELS)
            elif requested_ct == "order":
                group_models = ["order"]
            else:
                group_models = []  # tüm tipler

            ct_ids_for_call: List[Optional[int]]
            if group_models:
                ct_ids_for_call = [reverse_ct[m] for m in group_models if m in reverse_ct]
            else:
                ct_ids_for_call = [None]  # tek call content_type filter'siz

            # SKU / sipariş no arama — client-side object_id filter için
            search_map = self._resolve_search(api, filters.get("q"), requested_ct)
            if search_map is not None and not any(search_map.values()):
                return {"total": 0, "items": []}
            allowed_obj_ids_by_model: Optional[Dict[str, set]] = None
            if search_map is not None:
                allowed_obj_ids_by_model = {
                    k: set(v) for k, v in search_map.items()
                }

            fi_url = (
                f"{api.base_url}channel/{self.channel_id}/failed_integrations/"
            )

            # Omnitron page-based pagination kullanıyor (`offset` çalışmaz,
            # `page` çalışır) ve yanıttaki `count` gerçek toplamı verir.
            # Server-side sayfalama YALNIZCA tek Omnitron çağrısı + arama yoksa
            # mümkün. "Tip: Ürün" (product+productprice+productstock = 3 çağrı)
            # ve SKU araması merge/filtre gerektirdiği için client-side kalır.
            single_source = len(ct_ids_for_call) == 1 and search_map is None

            if single_source:
                page = (offset // limit) + 1 if limit else 1
                call_params = dict(base_params)
                call_params["limit"] = limit
                call_params["page"] = page
                ct_id = ct_ids_for_call[0]
                if ct_id is not None:
                    call_params["content_type"] = ct_id
                data = _ok_json(api.session.get(fi_url, params=call_params))
                if isinstance(data, dict):
                    raw_items = data.get("results") or []
                    # `count` gerçek toplam (200 ile sınırlı değil).
                    total = data.get("count", len(raw_items))
                else:
                    raw_items = data or []
                    total = len(raw_items)
                # raw_items zaten doğru sayfa — client-side slice YOK.
            else:
                # Çok-kaynak / arama: her kaynağı çek, merge, client-side sayfala.
                # `total` = kaynakların gerçek `count` toplamı (arama varsa
                # filtrelenmiş uzunluk). NOT: bu özel filtrelerde erişilebilir
                # pencere kaynak başına LIST_MAX_LIMIT ile sınırlı.
                raw_items = []
                total = 0
                for ct_id in ct_ids_for_call:
                    call_params = dict(base_params)
                    call_params["limit"] = self.LIST_MAX_LIMIT
                    if ct_id is not None:
                        call_params["content_type"] = ct_id
                    data = _ok_json(api.session.get(fi_url, params=call_params))
                    if isinstance(data, dict):
                        entries = data.get("results") or []
                        src_count = data.get("count", len(entries))
                    else:
                        entries = data or []
                        src_count = len(entries)
                    if allowed_obj_ids_by_model is not None:
                        entries = [
                            e for e in entries
                            if ct_map.get(e.get("content_type"))
                            and int(e.get("object_id") or 0)
                            in allowed_obj_ids_by_model.get(
                                ct_map.get(e.get("content_type")), set()
                            )
                        ]
                        total += len(entries)
                    else:
                        total += src_count
                    raw_items.extend(entries)
                # İstemci-side pagination (sınırlı pencere).
                raw_items = raw_items[offset : offset + limit]

            product_ids: List[int] = []
            order_ids: List[int] = []
            price_ids: List[int] = []
            stock_ids: List[int] = []
            for it in raw_items:
                model = ct_map.get(it.get("content_type"))
                obj_id = it.get("object_id")
                if obj_id is None:
                    continue
                if model == "product":
                    product_ids.append(int(obj_id))
                elif model == "order":
                    order_ids.append(int(obj_id))
                elif model == "productprice":
                    price_ids.append(int(obj_id))
                elif model == "productstock":
                    stock_ids.append(int(obj_id))

            products = self._fetch_entities(api, "products", product_ids)
            orders = self._fetch_entities(api, "orders", order_ids)
            prices = self._fetch_entities(
                api, f"channel/{self.channel_id}/product_prices", price_ids
            )
            stocks = self._fetch_entities(
                api, f"channel/{self.channel_id}/product_stocks", stock_ids
            )

            # ProductPrice/ProductStock FK product için ikinci tur fetch
            related_product_ids = [
                int(p["product"]) for p in prices.values() if p.get("product")
            ] + [
                int(s["product"]) for s in stocks.values() if s.get("product")
            ]
            related_product_ids = [
                pid for pid in related_product_ids if pid not in products
            ]
            if related_product_ids:
                products.update(
                    self._fetch_entities(api, "products", related_product_ids)
                )

            # IntegrationAction → local_batch_id eşlemesi (Log bağlantısı için)
            batch_map = self._fetch_batch_request_ids(api, raw_items)

            items: List[Dict[str, Any]] = []
            for it in raw_items:
                model = ct_map.get(it.get("content_type")) or None
                obj_id = it.get("object_id")
                entity_name: Optional[str] = None
                entity_display: Optional[str] = None
                if model == "product" and obj_id in products:
                    entity_name = products[obj_id].get("sku")
                    entity_display = products[obj_id].get("name")
                elif model == "order" and obj_id in orders:
                    entity_name = orders[obj_id].get("number")
                    entity_display = orders[obj_id].get("status")
                elif model == "productprice" and obj_id in prices:
                    pr = prices[obj_id]
                    pid = pr.get("product")
                    product = products.get(int(pid)) if pid else None
                    entity_name = product.get("sku") if product else None
                    entity_display = (
                        f"{product.get('name')} · price={pr.get('price')}"
                        if product
                        else f"price={pr.get('price')}"
                    )
                elif model == "productstock" and obj_id in stocks:
                    st = stocks[obj_id]
                    pid = st.get("product")
                    product = products.get(int(pid)) if pid else None
                    entity_name = product.get("sku") if product else None
                    entity_display = (
                        f"{product.get('name')} · stock={st.get('stock')}"
                        if product
                        else f"stock={st.get('stock')}"
                    )

                retry = it.get("retry_count") or 0
                max_retry = it.get("max_retry_count") or 0
                ia_id = it.get("integration_action")
                items.append({
                    "id": it.get("pk") or it.get("id"),
                    "channel_id": self.channel_id,
                    "content_type": model,
                    "object_id": obj_id,
                    "entity_name": entity_name,
                    "entity_display": entity_display,
                    "reason_type": it.get("reason_type"),
                    "is_active": bool(it.get("is_active")),
                    "retry_count": retry,
                    "max_retry_count": max_retry,
                    "remaining_attempts": max(0, max_retry - retry),
                    "expiration_date": it.get("expiration_date"),
                    "created_date": it.get("created_date"),
                    "modified_date": it.get("modified_date"),
                    "integration_action_remote_id": None,
                    "batch_request_id": (
                        batch_map.get(int(ia_id)) if ia_id else None
                    ),
                    "log_id": it.get("log_id"),
                })

            return {"total": total, "items": items}

    def _delete_one(self, api, pk: int) -> None:
        """
        FailedIntegration'ı siler. İlişkili IntegrationAction `remote_id` boşsa
        (kayıt Boyner'a hiç gitmemiş → tarihi koruma değeri yok) IA da silinir
        ki bir sonraki sync cycle'ında obje pipeline'a yeniden girsin.

        `remote_id` doluysa IA'ya dokunulmaz — remote tarafta zaten bir kayıt
        oluşmuş, silmek veri tutarsızlığı yaratır.
        """
        fi_resp = api.session.get(
            f"{api.base_url}channel/{self.channel_id}/failed_integrations/{pk}/"
        )
        ia_pk: Optional[int] = None
        if fi_resp.ok:
            try:
                ia_pk = (fi_resp.json() or {}).get("integration_action")
            except Exception:
                ia_pk = None

        resp = api.session.delete(
            f"{api.base_url}channel/{self.channel_id}/failed_integrations/{pk}/"
        )
        if not resp.ok:
            _raise_omnitron_error(resp, "delete_failed_integration")

        if not ia_pk:
            return
        ia_resp = api.session.get(
            f"{api.base_url}channel/{self.channel_id}/integration_actions/{ia_pk}/"
        )
        if not ia_resp.ok:
            return
        try:
            ia = ia_resp.json() or {}
        except Exception:
            return
        if ia.get("remote_id"):
            return
        api.session.delete(
            f"{api.base_url}channel/{self.channel_id}/integration_actions/{ia_pk}/"
        )

    def delete(self, pk: int) -> None:
        with OmnitronIntegration(create_batch=False) as omnitron:
            self._delete_one(omnitron.api, pk)

    def delete_bulk(self, ids: List[int]) -> Dict[str, Any]:
        deleted = 0
        failed: List[Dict[str, Any]] = []
        with OmnitronIntegration(create_batch=False) as omnitron:
            for pk in ids:
                try:
                    self._delete_one(omnitron.api, pk)
                    deleted += 1
                except HTTPException as exc:
                    failed.append({"id": pk, "error": str(exc.detail)})
                except Exception as exc:  # noqa: BLE001
                    failed.append({"id": pk, "error": str(exc)})
        return {"deleted": deleted, "failed": failed}

    def get_conf(self) -> Dict[str, Any]:
        with OmnitronIntegration(create_batch=False) as omnitron:
            resp = omnitron.api.session.get(
                f"{omnitron.api.base_url}channels/{self.channel_id}/"
            )
            if not resp.ok:
                _raise_omnitron_error(resp, "get_channel")
            conf = (resp.json().get("conf") or {})
            return conf.get("FAILED_INTEGRATION") or {}

    def update_conf(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with OmnitronIntegration(create_batch=False) as omnitron:
            api = omnitron.api
            url = f"{api.base_url}channels/{self.channel_id}/"
            get_resp = api.session.get(url)
            if not get_resp.ok:
                _raise_omnitron_error(get_resp, "get_channel")
            channel = get_resp.json()
            conf = dict(channel.get("conf") or {})
            fi_conf = dict(conf.get("FAILED_INTEGRATION") or {})

            for key, value in (patch or {}).items():
                if isinstance(value, dict):
                    merged = dict(fi_conf.get(key) or {})
                    merged.update(value)
                    fi_conf[key] = merged
                else:
                    fi_conf[key] = value

            conf["FAILED_INTEGRATION"] = fi_conf
            patch_resp = api.session.patch(url, json={"conf": conf})
            if not patch_resp.ok:
                _raise_omnitron_error(patch_resp, "update_channel_conf")
            return fi_conf
