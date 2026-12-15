from typing import List

from channel_app.core import settings
from channel_app.core.data import (
    CategoryTreeDto,
    ErrorReportDto,
    OperationalEventDto,
    AttributeDto,
)
from channel_app.core.settings import OmnitronIntegration, ChannelIntegration
from channel_app.logs.services import LogService
from channel_app.omnitron.constants import ContentType


def reports_to_open(report, is_success_log: bool) -> List[ErrorReportDto]:
    """Error reports a setup flow should open in Omnitron.

    Channel commands return a list of ErrorReportDto (`create_report`); older
    ones may still return a single report or None. Failed reports are always
    opened, successful ones only when `is_success_log` is set.
    """
    if report is None:
        return []
    reports = report if isinstance(report, (list, tuple)) else [report]
    return [r for r in reports if r and (is_success_log or not r.is_ok)]


class SetupService(object):
    def create_or_update_category_tree_and_nodes(self, is_success_log=False):
        log_service = LogService()
        log_service.create_flow(name="(Setup) Create or Update Category Tree and Nodes")

        try:
            with OmnitronIntegration(
                content_type=ContentType.category_tree.value) as omnitron_integration:
                channel_integration = ChannelIntegration()
                with log_service.step("get_category_tree_and_nodes"):
                    category_tree, report, _ = channel_integration.do_action(
                        key='get_category_tree_and_nodes',
                        batch_request=omnitron_integration.batch_request)

                category_tree: CategoryTreeDto
                report: List[ErrorReportDto]

                for error_report in reports_to_open(report, is_success_log):
                    with log_service.step("create_error_report"):
                        omnitron_integration.do_action(
                            key='create_error_report',
                            objects=error_report)
                        omnitron_integration.do_action(
                            key='create_operational_event',
                            objects=OperationalEventDto.from_error_report(error_report))

                with log_service.step("create_or_update_category_tree_and_nodes"):
                    omnitron_integration.do_action(
                        key='create_or_update_category_tree_and_nodes',
                        objects=category_tree)
        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()

    def create_or_update_category_attributes(self, is_success_log=False,
                                              max_workers=8):
        from concurrent.futures import ThreadPoolExecutor, as_completed

        log_service = LogService()
        log_service.create_flow(name="Create or Update Category Attributes")

        try:
            with OmnitronIntegration(
                    content_type=ContentType.attribute.value) as omnitron_integration:
                channel_integration = ChannelIntegration()
                _ = channel_integration.channel  # cache channel before threads

                with log_service.step("get_category_ids"):
                    category_integration_actions = omnitron_integration.do_action(
                        key='get_category_ids')

                with log_service.step("get_leaf_category_node_ids"):
                    leaf_nodes = omnitron_integration.do_action(
                        key='get_leaf_category_node_ids')
                    leaf_ids = {n.pk for n in leaf_nodes} if leaf_nodes else set()

                leaf_ias = [
                    ia for ia in category_integration_actions
                    if ia.remote_id and ia.object_id in leaf_ids
                ]

                def fetch_attributes(category_ia):
                    """Thread-safe attribute fetch."""
                    category, report, data = channel_integration.do_action(
                        key='get_category_attributes',
                        objects=category_ia,
                        batch_request=omnitron_integration.batch_request)
                    return category_ia, category, report

                with log_service.step("get_category_attributes (parallel)"):
                    results = []
                    with ThreadPoolExecutor(max_workers=max_workers) as executor:
                        futures = {
                            executor.submit(fetch_attributes, ia): ia
                            for ia in leaf_ias
                        }
                        for future in as_completed(futures):
                            try:
                                results.append(future.result())
                            except Exception as exc:
                                log_service.add_exception(exc)

                with log_service.step("bulk_create_or_update (sequential)"):
                    for category_ia, category, report in results:
                        for error_report in reports_to_open(report, is_success_log):
                            omnitron_integration.do_action(
                                key='create_error_report',
                                objects=error_report)

                        # NOT: attribute'suz kategoriyi None'a ÇEVİRME. İsimli
                        # CategoryDto (attributes=[]) geçmeli ki send MAS +
                        # attribute_set_config'i yazabilsin. Aksi halde o
                        # kategorideki ürünler get_mapped_products aşamasında
                        # config bulamaz (marketplace_attribute_set_config_100_1).
                        # None yalnızca get_category_attributes gerçekten
                        # başarısız olduğunda döner.
                        omnitron_integration.do_action(
                            key='bulk_create_or_update_category_attributes',
                            objects=(category_ia, category))
        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()

    def create_or_update_attributes(self, is_success_log=False):
        log_service = LogService()
        log_service.create_flow(name="Create or Update Attributes")

        try:
            with OmnitronIntegration(
                content_type=ContentType.attribute.value) as omnitron_integration:
                channel_integration = ChannelIntegration()
                with log_service.step("get_attributes"):
                    attributes, report, data = channel_integration.do_action(
                        key='get_attributes',
                        batch_request=omnitron_integration.batch_request
                    )

                attributes: List[AttributeDto]
                report: List[ErrorReportDto]

                for error_report in reports_to_open(report, is_success_log):
                    with log_service.step("create_error_report"):
                        omnitron_integration.do_action(
                            key='create_error_report',
                            objects=error_report)
                        omnitron_integration.do_action(
                            key='create_operational_event',
                            objects=OperationalEventDto.from_error_report(error_report))

                for attribute in attributes:
                    with log_service.step("create_or_update_channel_attribute"):
                        attr = omnitron_integration.do_action(
                            key="create_or_update_channel_attribute",
                            objects={"name": attribute.name,
                                    "remote_id": attribute.remote_id},
                        )[0]
                        
                    with log_service.step("get_or_create_channel_attribute_schema"):
                        omnitron_integration.do_action(
                            key="get_or_create_channel_attribute_schema",
                            objects={"name": f"{settings.OMNITRON_CHANNEL_ID} {attribute.name} Schema"},
                        )
                    for attr_value in attribute.values:
                        with log_service.step("create_or_update_channel_attribute_value", metadata={
                            "attribute_name": attr_value.name,
                            "remote_id": attr_value.remote_id
                        }):
                            omnitron_integration.do_action(
                                key="create_or_update_channel_attribute_value",
                                objects={
                                    "attribute": attr.pk,
                                    "label": attr_value.name,
                                    "value": attr_value.remote_id,
                                    "remote_id": attr_value.remote_id})
        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()

    def bulk_create_or_update_attributes(self, is_success_log=False):
        """Bulk endpoint kullanarak tüm attribute'ları tek seferde işler."""
        log_service = LogService()
        log_service.create_flow(name="Bulk Create or Update Attributes")

        try:
            with OmnitronIntegration(
                    content_type=ContentType.attribute.value) as omnitron_integration:
                channel_integration = ChannelIntegration()
                with log_service.step("get_attributes"):
                    attributes, report, data = channel_integration.do_action(
                        key='get_attributes',
                        batch_request=omnitron_integration.batch_request
                    )

                attributes: List[AttributeDto]

                for error_report in reports_to_open(report, is_success_log):
                    with log_service.step("create_error_report"):
                        omnitron_integration.do_action(
                            key='create_error_report',
                            objects=error_report)

                if attributes:
                    with log_service.step("bulk_create_or_update_attributes"):
                        omnitron_integration.do_action(
                            key='bulk_create_or_update_attributes',
                            objects=attributes)
        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()

    def update_channel_conf_schema(self):
        log_service = LogService()
        log_service.create_flow(name="Update Channel Conf Schema")

        try:
            with OmnitronIntegration(
                content_type=ContentType.channel.value) as omnitron_integration:
                channel_integration = ChannelIntegration()
                with log_service.step("get_channel_conf_schema"):
                    schema, _, _ = channel_integration.do_action(
                        key='get_channel_conf_schema',
                        batch_request=omnitron_integration.batch_request)

                with log_service.step("update_channel_conf_schema"):
                    omnitron_integration.do_action(key="update_channel_conf_schema",
                                                objects=schema)
        except Exception as fatal:
            log_service.add_exception(fatal)
            raise
        finally:
            log_service.save()
