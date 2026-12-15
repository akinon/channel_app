import uuid
from dataclasses import asdict
from typing import List, Generator, Union

from requests import exceptions as requests_exceptions

from omnisdk.omnitron.models import (
    Customer,
    Address,
    CargoCompany,
    Order,
    BatchRequest,
    CancellationRequest,
)
from omnisdk.omnitron.endpoints import ChannelIntegrationActionEndpoint

from channel_app.core import settings
from channel_app.core.data import (
    BatchRequestResponseDto,
    CancellationRequestDto,
    ChannelCancellationRequestDto,
    OmnitronCreateOrderDto,
    OmnitronOrderDto,
    ChannelCreateOrderDto,
    ErrorReportDto,
    OperationalEventDto,
    OrderBatchRequestResponseDto,
    CancelOrderDto,
    ChannelUpdateOrderItemDto,
)
from channel_app.core.settings import OmnitronIntegration, ChannelIntegration
from channel_app.logs.services import LogService
from channel_app.omnitron.batch_request import ClientBatchRequest
from channel_app.omnitron.constants import (
    BatchRequestStatus,
    ContentType,
    FailedReasonType,
)
from channel_app.omnitron.exceptions import (
    CargoCompanyException,
    OrderException,
)


_ADDRESS_EXC_LABELS = {
    "CountryException": ("country_mapping_missing", "ülke"),
    "CityException": ("city_mapping_missing", "il"),
    "TownshipException": ("township_mapping_missing", "ilçe"),
    "DistrictException": ("district_mapping_missing", "mahalle"),
}


def _format_address_exception(exc: Exception) -> str:
    """Adres mapping exception'ını UI için human-readable string'e çevirir."""
    code, label = _ADDRESS_EXC_LABELS.get(
        type(exc).__name__, ("address_mapping_missing", "adres")
    )
    params = getattr(exc, "params", {}) or {}
    remote_code = params.get("remote_code") or params.get("name") or ""
    return (
        f"{code}: {remote_code} için {label} mapping'i eksik. "
        f"Omnitron Adres Mapping ekranından eşleştirme yapın."
    )


def _address_lookup_reason(address_kind: str, command) -> str:
    """Boş adres sonucu için hangi alan/değerin eşleşmediğini anlatan sebep üret.

    `run()` mapping exception'ını yutup boş liste döndüğünden, komut üzerinde
    saklanan `mapping_exception` (ör. CityException(remote_code=3_ISTANBUL))
    okunur ve spesifik mesaja çevrilir. Yoksa Omnitron ham yanıtına, o da yoksa
    generic yönlendirmeye düşülür.

    address_kind: "Teslimat adresi" / "Fatura adresi" gibi bağlam etiketi.
    """
    mapping_exc = getattr(command, "mapping_exception", None)
    if mapping_exc is not None:
        return f"{address_kind}: {_format_address_exception(mapping_exc)}"

    detail = getattr(command, "last_error_response", None)
    if detail:
        return f"address_lookup_failed ({address_kind}): {detail}"

    return (
        f"address_lookup_failed ({address_kind}): Adres çözümlenemedi. "
        "Mapping ekranından eksik ülke/il/ilçe/mahalle eşleştirmesini ekleyin."
    )


class OrderService(object):
    batch_service = ClientBatchRequest

    def fetch_and_create_order(self, is_success_log=True):
        log_service = LogService()
        tx_id = uuid.uuid4()
        log_service.create_flow(
            name="OrderSync",
            transaction_id=tx_id,
        )

        try:
            with log_service.step("fetch_orders"):
                with OmnitronIntegration(
                    content_type=ContentType.order.value
                ) as omnitron_integration:

                    with log_service.step("get_orders"):
                        get_orders = ChannelIntegration().do_action(
                            key="get_orders",
                            batch_request=omnitron_integration.batch_request,
                        )

                    get_orders: Generator
                    order_batch_objects = []
                    while True:
                        try:
                            channel_create_order, report_list, _ = next(get_orders)
                        except StopIteration:
                            break

                        # tips
                        channel_create_order: ChannelCreateOrderDto
                        metadata = {"order_number": channel_create_order.order.number}

                        report_list: List[ErrorReportDto]
                        for report in report_list:
                            if is_success_log or not report.is_ok:
                                report.error_code = (
                                    f"{omnitron_integration.batch_request.local_batch_id}"
                                    f"-Channel-GetOrders_{channel_create_order.order.number}"
                                )
                                try:

                                    with log_service.step(
                                        "create_error_report", metadata=metadata
                                    ):
                                        omnitron_integration.do_action(
                                            key="create_error_report", objects=report
                                        )
                                        omnitron_integration.do_action(
                                            key="create_operational_event",
                                            objects=OperationalEventDto.from_error_report(report),
                                        )
                                except Exception as err:
                                    log_service.add_exception(err)
                                    raise

                        try:
                            with log_service.step("create_order", metadata=metadata):
                                # create_order returns (order, reason); its steps
                                # go into this OrderSync flow.
                                order, reason = self.create_order(
                                    omnitron_integration=omnitron_integration,
                                    channel_order=channel_create_order,
                                    log_service=log_service,
                                )
                                if order:
                                    log_service.record_outbound(
                                        [order], step_name="create_order"
                                    )
                                else:
                                    log_service.record_failed_rows(
                                        [
                                            {
                                                "pk": channel_create_order.order.number,
                                                "content_type": ContentType.order.value,
                                                "reason": reason or "order_create_failed",
                                            }
                                        ],
                                        step_name="create_order",
                                    )
                        except Exception as err:
                            log_service.add_exception(err)
                            raise

                        if order and omnitron_integration.batch_request.objects:
                            order_batch_objects.extend(
                                omnitron_integration.batch_request.objects
                            )

                    omnitron_integration.batch_request.objects = order_batch_objects

                    with log_service.step("batch_to_done"):
                        try:
                            self.batch_service(settings.OMNITRON_CHANNEL_ID).to_done(
                                batch_request=omnitron_integration.batch_request
                            )
                        except requests_exceptions.HTTPError as exc:
                            log_service.add_exception(exc)
                            if (
                                exc.response.status_code == 406
                                and "batch_request_status_100_1" in exc.response.text
                            ):
                                pass
                            else:
                                raise exc
        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()

    def _resolve_address(
        self,
        omnitron_integration: OmnitronIntegration,
        log_service: LogService,
        step_label: str,
        address_kind: str,
        address_data: dict,
    ) -> tuple[Union[Address, None], Union[str, None]]:
        """Tek bir adresi çöz. Başarılıysa (address, None), aksi halde (None, reason).

        `do_action_with_command` kullanır ki komut boş liste dönse bile üzerinde
        saklanan `mapping_exception`/`last_error_response` okunup hangi alan ve
        değerin eşleşmediğini içeren net bir sebep üretilebilsin.
        """
        with log_service.step(step_label):
            result, command = omnitron_integration.do_action_with_command(
                key="get_or_create_address", objects=address_data
            )
            if not result:
                reason = _address_lookup_reason(address_kind, command)
                log_service.add_exception(reason)
                return None, reason
            return result[0], None

    def create_order(
        self,
        omnitron_integration: OmnitronIntegration,
        channel_order: ChannelCreateOrderDto,
        log_service: Union[LogService, None] = None,
    ) -> tuple[Union[Order, None], Union[str, None]]:
        """Yeni sipariş yarat. Başarılı ise (order, None), aksi halde (None, reason).

        reason: human-readable hata sebebi. Mapping eksiklikleri için kullanıcı
        yönlendirmesi içerir (ör. "city_mapping_missing: 3_ISTANBUL").

        log_service: Üst flow'un LogService'i. Verilirse step'ler oraya eklenir
        ve ayrı flow yaratılmaz; aksi halde standalone "Create Order" flow'u
        açılır (geriye uyumluluk için).
        """
        owns_flow = log_service is None
        if owns_flow:
            log_service = LogService()
            tx_id = uuid.uuid4()
            log_service.create_flow(name="Create Order", transaction_id=tx_id)

        try:
            order = channel_order.order

            if not order.status:
                # Kanal adapter'ı statüyü çözemezse (ör. Boyner statüsü
                # Omnitron'a eşlenmemiş) status None gelir. Omnitron'a
                # göndermeden net sebeple dönüyoruz; aksi halde "status: Bu
                # alan boş bırakılmamalı" 400'ü cryptic IndexError'a dönüşürdü.
                # Sebep, çağıran orkestrasyonda failed row olarak ilgili flow'a
                # (ör. boyner "Fetch Orders" → process_order step'i) yazılır.
                return None, (
                    f"order_status_empty: '{order.number}' statüsü çözümlenemedi "
                    f"(kanal statüsü Omnitron'a eşlenmemiş olabilir)"
                )

            with log_service.step("get_or_create_customer"):
                try:
                    customer = omnitron_integration.do_action(
                        key="get_or_create_customer", objects=order.customer
                    )[0]
                except Exception as exc:
                    log_service.add_exception(exc)
                    return None, f"customer_create_failed: {exc}"

            customer: Customer
            with log_service.step("combine_addresses"):
                shipping_address, reason = self._resolve_address(
                    omnitron_integration,
                    log_service,
                    step_label="get_or_create_address (shipping)",
                    address_kind="Teslimat adresi",
                    address_data={
                        "customer": customer,
                        "address": order.shipping_address,
                    },
                )
                if reason:
                    return None, reason

                billing_address, reason = self._resolve_address(
                    omnitron_integration,
                    log_service,
                    step_label="get_or_create_address (billing)",
                    address_kind="Fatura adresi",
                    address_data={
                        "customer": customer,
                        "address": order.billing_address,
                    },
                )
                if reason:
                    return None, reason

            shipping_address: Address
            billing_address: Address

            with log_service.step("get_cargo_company"):
                try:
                    cargo_company = omnitron_integration.do_action(
                        key="get_cargo_company", objects=order.cargo_company
                    )[0]
                except (CargoCompanyException, IndexError) as exc:
                    log_service.add_exception(exc)
                    return None, f"cargo_company_missing: {order.cargo_company}"

            cargo_company: CargoCompany

            order_data = asdict(order)
            order_data["customer"] = customer.pk
            order_data["shipping_address"] = shipping_address.pk
            order_data["billing_address"] = billing_address.pk
            order_data["cargo_company"] = cargo_company.pk

            with log_service.step("create_order_dto"):
                omnitron_order = OmnitronOrderDto(**order_data)

            with log_service.step("create_omnitron_order_dto"):
                create_order_dto = OmnitronCreateOrderDto(
                    order=omnitron_order, order_item=channel_order.order_item
                )

            with log_service.step("create_order"):
                try:
                    orders, create_cmd = omnitron_integration.do_action_with_command(
                        key="create_order", objects=create_order_dto
                    )
                    if not orders:
                        # `run()` doğrulama/HTTP hatasında exception'ı yutup boş
                        # liste döner ama Omnitron ham yanıtını komutun
                        # `last_error_response`'una yazar. Cryptic `orders[0]`
                        # IndexError'u yerine bu net sebebi dönüyoruz; çağıran
                        # orkestrasyon bunu failed row olarak ilgili flow'a yazar.
                        detail = getattr(create_cmd, "last_error_response", None)
                        return None, (
                            f"order_create_failed: {detail}" if detail else
                            "order_create_failed: Omnitron sipariş oluşturmadı "
                            "(zorunlu alan/doğrulama hatası olabilir)"
                        )
                    order = orders[0]
                except (OrderException, IndexError) as exc:
                    log_service.add_exception(exc)
                    return None, f"order_create_failed: {exc}"

            return order, None
        except Exception as exc:
            log_service.add_exception(exc)
            raise
        finally:
            if owns_flow:
                log_service.save()

    def fetch_and_update_order_items(self, is_success_log=True):
        log_service = LogService()
        tx_id = uuid.uuid4()
        log_service.create_flow(
            name="Fetch and Update Order Items", transaction_id=tx_id
        )

        try:
            with log_service.step("fetch_and_update_order_items"):
                with OmnitronIntegration(
                    content_type=ContentType.order.value
                ) as omnitron_integration:

                    with log_service.step("get_updated_order_items"):
                        get_updated_orders = ChannelIntegration().do_action(
                            key="get_updated_order_items",
                            batch_request=omnitron_integration.batch_request,
                        )
                    get_updated_orders: Generator
                    order_batch_objects = []
                    while True:
                        try:
                            channel_update_order, report_list, _ = next(
                                get_updated_orders
                            )
                        except StopIteration:
                            break

                        # tips
                        channel_update_order: ChannelUpdateOrderItemDto
                        report_list: List[ErrorReportDto]
                        for report in report_list:
                            if report and (is_success_log or not report.is_ok):
                                report.error_code = (
                                    f"{omnitron_integration.batch_request.local_batch_id}"
                                    f"_GetUpdatedOrders_{channel_update_order.remote_id}"
                                )

                                with log_service.step(
                                    "create_error_report",
                                    metadata=channel_update_order.order_number,
                                ):
                                    omnitron_integration.do_action(
                                        key="create_error_report", objects=report
                                    )
                                    omnitron_integration.do_action(
                                        key="create_operational_event",
                                        objects=OperationalEventDto.from_error_report(report),
                                    )

                        with log_service.step("update_order_items"):
                            omnitron_integration.do_action(
                                key="update_order_items", objects=channel_update_order
                            )

                    omnitron_integration.batch_request.objects = order_batch_objects

                    with log_service.step("batch_to_done"):
                        self.batch_service(settings.OMNITRON_CHANNEL_ID).to_done(
                            batch_request=omnitron_integration.batch_request
                        )
        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()

    def update_orders(self, is_sync=True, is_success_log=True, add_order_items=False):
        log_service = LogService()
        tx_id = uuid.uuid4()
        log_service.create_flow(name="Update Orders", transaction_id=tx_id)

        try:
            with log_service.step("update_orders"):
                with OmnitronIntegration(
                    content_type=ContentType.order.value
                ) as omnitron_integration:

                    with log_service.step("get_orders"):
                        orders = omnitron_integration.do_action(key="get_orders")

                    orders: List[Order]
                    first_order_count = len(orders)
                    if add_order_items:
                        with log_service.step("get_order_items_with_order"):
                            orders = orders and omnitron_integration.do_action(
                                key="get_order_items_with_order", objects=orders
                            )

                    if not orders:
                        if first_order_count:
                            omnitron_integration.batch_request.objects = None

                            with log_service.step("batch_to_fail"):
                                self.batch_service(
                                    omnitron_integration.channel_id
                                ).to_fail(omnitron_integration.batch_request)
                        return

                    with log_service.step("send_updated_orders"):
                        response_data, reports, data = ChannelIntegration().do_action(
                            key="send_updated_orders",
                            objects=orders,
                            batch_request=omnitron_integration.batch_request,
                            is_sync=True,
                        )
                        log_service.record_channel_response(
                            sent=data,
                            responses=response_data,
                            content_type=ContentType.order.value,
                        )

                    # tips
                    response_data: List[OrderBatchRequestResponseDto]
                    reports: List[ErrorReportDto]
                    data: List[Order]

                    if not is_sync:
                        if reports[0].is_ok:
                            with log_service.step("batch_send_to_remote"):
                                self.batch_service(
                                    settings.OMNITRON_CHANNEL_ID
                                ).to_sent_to_remote(
                                    batch_request=omnitron_integration.batch_request
                                )
                        else:
                            is_sync = True

                    if reports and (is_success_log or not reports[0].is_ok):
                        for report in reports:
                            with log_service.step("create_error_report"):
                                omnitron_integration.do_action(
                                    key="create_error_report", objects=report
                                )
                                omnitron_integration.do_action(
                                    key="create_operational_event",
                                    objects=OperationalEventDto.from_error_report(report),
                                )

                    if is_sync:
                        with log_service.step("process_order_batch_requests"):
                            omnitron_integration.do_action(
                                key="process_order_batch_requests",
                                objects=response_data,
                            )
        except Exception as e:
            log_service.add_exception(e)
            raise
        finally:
            log_service.save()

    def get_order_batch_requests(self, is_success_log=False):
        log_service = LogService()
        tx_id = uuid.uuid4()
        log_service.create_flow(name="Get Order Batch Requests", transaction_id=tx_id)

        try:
            with log_service.step("get_order_batch_requests"):
                with OmnitronIntegration(create_batch=False) as omnitron_integration:
                    with log_service.step("get_batch_requests"):
                        batch_request_data = omnitron_integration.do_action(
                            "get_batch_requests",
                            params={
                                "status": ["sent_to_remote", "ongoing"],
                                "content_type": ContentType.order.value,
                            },
                        )

                    # tips
                    batch_request_data: List[BatchRequest]

                    for batch_request in batch_request_data:
                        with log_service.step("check_orders"):
                            (
                                response_data,
                                report,
                                data,
                            ) = ChannelIntegration().do_action(
                                key="check_orders", objects=batch_request
                            )
                            log_service.record_channel_response(
                                sent=None,
                                responses=response_data,
                                content_type=ContentType.order.value,
                            )

                        # tips
                        response_data: List[OrderBatchRequestResponseDto]
                        report: ErrorReportDto
                        data: BatchRequest

                        if report and (is_success_log or not report.is_ok):
                            with log_service.step("create_error_report"):
                                omnitron_integration.do_action(
                                    key="create_error_report", objects=report
                                )
                                omnitron_integration.do_action(
                                    key="create_operational_event",
                                    objects=OperationalEventDto.from_error_report(report),
                                )

                        if response_data:
                            omnitron_integration.batch_request = batch_request_data

                            with log_service.step("process_order_batch_requests"):
                                omnitron_integration.do_action(
                                    key="process_order_batch_requests",
                                    objects=response_data,
                                )
        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()

    def fetch_and_create_cancel(self, is_success_log=True):
        log_service = LogService()
        tx_id = uuid.uuid4()
        log_service.create_flow(name="Fetch and Create Cancel", transaction_id=tx_id)

        try:
            with log_service.step("fetch_and_create_cancel"):
                with OmnitronIntegration(
                    content_type=ContentType.order.value
                ) as omnitron_integration:
                    with log_service.step("get_cancelled_orders"):
                        get_cancelled_order = ChannelIntegration().do_action(
                            key="get_cancelled_orders",
                            batch_request=omnitron_integration.batch_request,
                        )

                    get_cancelled_order: Generator

                    while True:
                        try:
                            cancel_order_dto, report, _ = next(get_cancelled_order)
                        except StopIteration:
                            break

                        # tips
                        cancel_order_dto: CancelOrderDto
                        report: ErrorReportDto

                        if report and (is_success_log or not report.is_ok):
                            with log_service.step("create_error_report"):
                                omnitron_integration.do_action(
                                    key="create_error_report", objects=report
                                )
                                omnitron_integration.do_action(
                                    key="create_operational_event",
                                    objects=OperationalEventDto.from_error_report(report),
                                )

                        with log_service.step("create_cancel"):
                            self.create_cancel(
                                omnitron_integration=omnitron_integration,
                                cancel_order_dto=cancel_order_dto,
                            )

        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()

    def create_cancel(
        self,
        omnitron_integration: OmnitronIntegration,
        cancel_order_dto: CancelOrderDto,
    ):
        success_datas: List[Order] = omnitron_integration.do_action(
            key="create_order_cancel", objects=cancel_order_dto
        )
        try:
            success_data = success_datas[0]
            return success_data
        except IndexError:
            return

    def fetch_and_create_cancellation_requests(self, is_success_log=True):
        log_service = LogService()
        tx_id = uuid.uuid4()
        log_service.create_flow(
            name="Fetch and Create Cancellation Requests", transaction_id=tx_id
        )

        try:
            with log_service.step("fetch_and_create_cancellation_requests"):
                with OmnitronIntegration(
                    content_type=ContentType.cancellation_request.value
                ) as omnitron_integration:
                    with log_service.step("get_cancellation_requests"):
                        get_cancellation_requests = ChannelIntegration().do_action(
                            key="get_cancellation_requests",
                            batch_request=omnitron_integration.batch_request,
                        )

                    get_cancellation_requests: Generator
                    while True:
                        try:
                            cancellation_request, report_list, _ = next(
                                get_cancellation_requests
                            )
                        except StopIteration:
                            break

                        # tips
                        cancellation_request: CancellationRequestDto
                        report_list: List[ErrorReportDto]
                        for report in report_list:
                            if report and (is_success_log or not report.is_ok):
                                report.error_code = (
                                    f"{omnitron_integration.batch_request.local_batch_id}"
                                    f"-Channel-GetCancellationRequests_{cancellation_request.order_item}"
                                )

                                with log_service.step("create_error_report"):
                                    omnitron_integration.do_action(
                                        key="create_error_report", objects=report
                                    )
                                    omnitron_integration.do_action(
                                        key="create_operational_event",
                                        objects=OperationalEventDto.from_error_report(report),
                                    )

                        # omnitron integration do action create_cancellation_request
                        with log_service.step("create_cancellation_requests"):
                            cancellation_request_response = (
                                omnitron_integration.do_action(
                                    key="create_cancellation_requests",
                                    objects=cancellation_request,
                                )
                            )
                    try:
                        with log_service.step("batch_to_done"):
                            self.batch_service(settings.OMNITRON_CHANNEL_ID).to_done(
                                batch_request=omnitron_integration.batch_request
                            )
                    except requests_exceptions.HTTPError as exc:
                        log_service.add_exception(exc)
                        if (
                            exc.response.status_code == 406
                            and "batch_request_status_100_1" in exc.response.text
                        ):
                            pass
                        else:
                            raise exc
        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()

    def update_cancellation_requests(self, is_success_log=True):
        log_service = LogService()
        log_service.create_flow(name="Update Cancellation Requests")

        try:
            with log_service.step("update_cancellation_requests"):
                with OmnitronIntegration(
                    content_type=ContentType.cancellation_request.value
                ) as omnitron_integration:
                    with log_service.step("get_cancellation_requests_update"):
                        cancellation_requests = omnitron_integration.do_action(
                            key="get_cancellation_requests_update", objects={}
                        )

                    cancellation_requests: List[CancellationRequest]

                    if not cancellation_requests:
                        omnitron_integration.batch_request.objects = None
                        with log_service.step("batch_to_fail"):
                            self.batch_service(omnitron_integration.channel_id).to_fail(
                                omnitron_integration.batch_request
                            )

                        return

                    batch_request_object_list = []

                    for cancellation_request in cancellation_requests:
                        with log_service.step("get_channel_order_item"):
                            remote_order_item = self.get_channel_order_item(
                                omnitron_integration, cancellation_request.order_item
                            )

                        with log_service.step("get_channel_reason"):
                            remote_reason = self.get_channel_reason(
                                omnitron_integration, cancellation_request.reason
                            )

                        with log_service.step("get_channel_cancellation_request"):
                            remote_cancellation_request = (
                                self.get_channel_cancellation_request(
                                    omnitron_integration, cancellation_request.id
                                )
                            )

                        with log_service.step(
                            "create_channel_cancellation_request_dto"
                        ):
                            channel_cancellation_request = ChannelCancellationRequestDto(
                                cancellation_type=cancellation_request.cancellation_type,
                                status=cancellation_request.status,
                                order_item=remote_order_item,
                                reason=remote_reason,
                                description=cancellation_request.description,
                                remote_id=remote_cancellation_request,
                            )

                        with log_service.step(
                            "update_cancellation_request",
                            metadata=channel_cancellation_request.remote_id,
                        ):
                            (
                                response_data,
                                reports,
                                data,
                            ) = ChannelIntegration().do_action(
                                key="update_cancellation_request",
                                objects=channel_cancellation_request,
                                batch_request=omnitron_integration.batch_request,
                                is_sync=True,
                            )

                        # tips
                        response_data: List[BatchRequestResponseDto]
                        reports: List[ErrorReportDto]
                        data: List[ChannelCancellationRequestDto]

                        if reports and (is_success_log or not reports[0].is_ok):
                            for report in reports:
                                with log_service.step("create_error_report"):
                                    omnitron_integration.do_action(
                                        key="create_error_report", objects=report
                                    )
                                    omnitron_integration.do_action(
                                        key="create_operational_event",
                                        objects=OperationalEventDto.from_error_report(report),
                                    )

                        if response_data:
                            failed_reason_type = None
                        else:
                            failed_reason_type = FailedReasonType.remote.value

                        batch_request_object_dto = dict(
                            pk=cancellation_request.id,
                            version_date=cancellation_request.modified_date,
                            content_type=ContentType.cancellation_request.value,
                            failed_reason_type=failed_reason_type,
                            remote_id=remote_cancellation_request,
                        )

                        batch_request_object_list.append(batch_request_object_dto)

                    status = BatchRequestStatus.fail.value
                    if any(
                        [
                            br["failed_reason_type"] is None
                            for br in batch_request_object_list
                        ]
                    ):
                        status = BatchRequestStatus.done.value

                    omnitron_integration.batch_request.objects = (
                        batch_request_object_list
                    )
                    service = self.batch_service(omnitron_integration.channel_id)

                    if status == BatchRequestStatus.done.value:
                        with log_service.step("batch_to_done"):
                            service.to_done(
                                batch_request=omnitron_integration.batch_request
                            )
                    else:
                        with log_service.step("batch_to_fail"):
                            service.to_fail(
                                batch_request=omnitron_integration.batch_request
                            )
        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()

    def get_channel_order_item(self, omnitron_integration, order_item):
        channel_id = omnitron_integration.channel_id
        end_point = ChannelIntegrationActionEndpoint(channel_id=channel_id)
        params = {
            "channel": channel_id,
            "content_type_name": ContentType.order_item.value,
            "object_id": order_item,
        }
        integration_action = end_point.list(params=params)
        if not integration_action:
            return Exception("Order item remote id not found: {}".format(order_item))
        if len(integration_action) > 1:
            return Exception(
                "Multiple order item remote id found: {}".format(order_item)
            )
        return integration_action[0].remote_id

    def get_channel_reason(self, omnitron_integration, omnitron_reason):
        configuration = omnitron_integration.channel.conf
        # configuration icinde yer alan reason_mapping anahtari bir json objesi,
        # key channel_reason value omnitron_reason olan bir dict objesinden
        # channel_reason'u döndürür
        for channel_reason, omni_reason in configuration.get("reason_mapping", {}):
            if omnitron_reason == omni_reason:
                return channel_reason

        return "10"

    def get_channel_cancellation_request(
        self, omnitron_integration, omnitron_cancel_request_pk
    ):
        channel_id = omnitron_integration.channel_id
        end_point = ChannelIntegrationActionEndpoint(channel_id=channel_id)
        params = {
            "channel": channel_id,
            "content_type_name": ContentType.cancellation_request.value,
            "object_id": omnitron_cancel_request_pk,
        }
        integration_action = end_point.list(params=params)
        if not integration_action:
            return Exception(
                "Cancellation request remote id not found: {}".format(
                    omnitron_cancel_request_pk
                )
            )
        if len(integration_action) > 1:
            return Exception(
                "Multiple cancellation request remote id found: {}".format(
                    omnitron_cancel_request_pk
                )
            )
        return integration_action[0].remote_id
