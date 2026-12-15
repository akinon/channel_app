from contextlib import contextmanager
import json
import logging
import os
import re
import traceback
from typing import Optional
import uuid
from datetime import datetime, timezone
import boto3
from sqlalchemy.orm import scoped_session, sessionmaker

from channel_app.database.models import (
    LogEntityEventModel,
    LogFlowLastRunModel,
    LogFlowModel,
    LogStepExceptionModel,
    LogStepModel,
)
from channel_app.database.services import DatabaseService
from channel_app.logs.encoders import UUIDEncoder
from channel_app.logs.enums import LogFlowAuthor, LogStepStatus
from channel_app.logs.summary_builders import build_entity_tuple


logger = logging.getLogger(__name__)

_FAIL_STATUS = "FAIL"


def _attr(obj, key):
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def rejected_rows(responses, content_type: Optional[str]) -> list:
    """Turns channel batch responses into `record_failed_rows` rows.

    Accepts the DTO lists ChannelIntegration returns (Product/Order/
    BatchRequestResponseDto). Rows the marketplace rejected (status FAIL)
    become `{sku | pk, content_type, reason}`; anything else is ignored, so
    unexpected shapes never raise.
    """
    if not isinstance(responses, (list, tuple)):
        return []
    rows = []
    for response in responses:
        if response is None or isinstance(response, (str, int, float)):
            continue
        status = _attr(response, "status")
        status = getattr(status, "value", status)
        if str(status).upper() != _FAIL_STATUS:
            continue
        sku = _attr(response, "sku")
        identifier = sku or _attr(response, "number") or _attr(response, "remote_id")
        if not identifier:
            continue
        rows.append({
            "sku" if sku else "pk": str(identifier),
            "content_type": content_type,
            "reason": _attr(response, "message") or "rejected_by_channel",
        })
    return rows


class LogService:
    database_service = DatabaseService()

    def __init__(self):
        self.flow = {}
        self.steps = []
        self.exceptions = []
        #: Pipeline boyunca ürünün step-by-step evolution'u.
        #: Şekil: `{pk_str: {"sku": ..., "steps": {step_name: delta_dict, ...}}}`
        #: Step-level `sample_outputs`'a göre çok daha kompakt — baseline
        #: (pk/sku) her ürün için tek kere tutulur, her step sadece kendi
        #: katkısını yazar.
        self.sample_evolution: dict = {}

        self.db_engine = self.database_service.create_engine()
        self.s3_client = create_storage_client()

    def create_flow(
        self,
        name: str,
        transaction_id: str = None,
        flow_author: LogFlowAuthor = LogFlowAuthor.system,
    ):
        self.flow = {
            "id": uuid.uuid4(),
            "transaction_id": transaction_id or str(uuid.uuid4()),
            "flow_name": name,
            "flow_author": flow_author.value,
            "started_at": datetime.now(timezone.utc),
        }

    @contextmanager
    def step(self, name: str, metadata: Optional[dict] = None,
             remote_io: bool = False):
        """
        :param remote_io: True when the step's payload represents outbound or
            inbound raw I/O with an external system (e.g. sending a request to
            the remote marketplace, receiving a raw batch from Omnitron). Such
            steps are always persisted to DB and keep their full payload for
            later inspection, regardless of row-level status.
        """
        now = datetime.now(timezone.utc)
        self._add_step(name, start=True, metadata=metadata, remote_io=remote_io)
        try:
            yield
            self._add_step(name, end=True)
        except Exception as exc:
            self.add_exception(exc)
            for step in reversed(self.steps):
                if (
                    step["step_name"] == name
                    and step.get("status") == LogStepStatus.in_progress.value
                ):
                    step["end_time"] = now
                    step["status"] = LogStepStatus.failure.value
                    step["error"] = str(exc)
                    break
            raise

    def record_outbound(self, objects, step_name: Optional[str] = None):
        """
        Marks the current step as `remote_io=True` and appends entity snapshots
        to its metadata under `outbound_payload`. Entities are extracted via the
        registered summary builder for the step_name.

        Called from service layer right after a successful outbound send so the
        log file can later answer "what did we send for SKU X?" without
        duplicating the full payload in the DB.
        """
        if not self.steps:
            return
        step = self.steps[-1]
        target_step_name = step_name or step.get("step_name")
        if step_name and step.get("step_name") != step_name:
            for s in reversed(self.steps):
                if s.get("step_name") == step_name:
                    step = s
                    break
        step["remote_io"] = True
        snapshots = []
        for obj in objects or []:
            tup = build_entity_tuple(target_step_name, obj)
            if not tup:
                continue
            entity_type, entity_id, summary = tup
            snapshots.append(
                {"entity_type": entity_type, "entity_id": entity_id, "summary": summary}
            )
        if snapshots:
            step.setdefault("metadata", {})["outbound_payload"] = snapshots

    def record_failed_rows(self, rows, step_name: Optional[str] = None):
        """Failed satır kayıtlarını mevcut step metadata'sına ekler.

        Her row dict olmalı; en azından entity tanımlayıcı (`sku`, `pk` veya
        `order_number`) ve `reason` içermeli. `_build_entity_events` bu format'ı
        okuyup `LogEntityEventModel(event_kind='failed')` üretir, böylece UI'da
        "Hatalı Satırlar" tablosunda görünür.

        Order için örnek:
            log_service.record_failed_rows(
                [{"pk": "TEST-001", "content_type": "order", "reason": "..."}],
                step_name="create_order",
            )
        """
        if not self.steps or not rows:
            return
        step = self.steps[-1]
        target_step_name = step_name or step.get("step_name")
        if target_step_name and step.get("step_name") != target_step_name:
            for s in reversed(self.steps):
                if s.get("step_name") == target_step_name:
                    step = s
                    break
        normalized = [r for r in rows if isinstance(r, dict)]
        if not normalized:
            return
        metadata = step.setdefault("metadata", {})
        existing = metadata.get("failed_rows") or []
        metadata["failed_rows"] = [*existing, *normalized]
        metadata["failed_count"] = len(metadata["failed_rows"])

    def record_channel_response(self, sent=None, responses=None,
                                content_type: Optional[str] = None,
                                step_name: Optional[str] = None):
        """Records one marketplace send/check on the current step.

        Call right after `ChannelIntegration().do_action(key="send_*" |
        "check_*")`: `sent` are the objects sent (None for check flows) and
        `responses` the returned batch response DTOs. Sent objects become
        `sent` entity events, rejected rows become `failed` ones; either makes
        the flow persisted. Best-effort: a logging problem never breaks the
        integration flow.
        """
        try:
            if sent:
                self.record_outbound(sent, step_name=step_name)
            rows = rejected_rows(responses, content_type)
            if rows:
                self.record_failed_rows(rows, step_name=step_name)
        except Exception:  # noqa: BLE001 — logging must not break the flow
            logger.exception("record_channel_response failed")

    def enrich_step(self, integration, action_key: str, input_objects,
                    step_name: Optional[str] = None, **extra_kwargs):
        """
        Runs an enrichment command via `integration.do_action_with_command` inside a
        log step and attaches per-row diagnostics (input/output/failed counts and
        failed object details) to the step metadata.

        Flow-level step status reflects whether the command completed successfully;
        row-level failures are recorded in metadata, not in step status.

        :param integration: Integration instance (must implement do_action_with_command)
        :param action_key: Command registry key to execute
        :param input_objects: Objects passed to the command
        :param step_name: Optional step name override (defaults to action_key)
        :param extra_kwargs: Additional kwargs forwarded to the command
        :return: Command result (same as do_action)
        """
        input_count = len(input_objects) if input_objects else 0
        name = step_name or action_key
        with self.step(name):
            result, cmd = integration.do_action_with_command(
                key=action_key, objects=input_objects, **extra_kwargs
            )
            self.steps[-1].setdefault("metadata", {}).update(
                _build_enrichment_metadata(input_count, result, cmd)
            )
            self._record_sample_evolution(name, result, cmd)
        return result

    def _record_sample_evolution(self, step_name: str, output, cmd) -> None:
        """
        Her enrichment step sonrası flow-level `sample_evolution` dict'ine
        ürünün bu step'teki *delta*'sını yazar. Ürün kimliği (pk + sku) her
        ürün için bir kere tutulur; step'ler kendi dict'leri altında.

        Fail edenler dahil edilmez — onların tam `sample_payload`'u step
        metadata'daki `failed_rows`'da zaten var.
        """
        if not output:
            return
        failed_list = getattr(cmd, "failed_object_list", None) or []
        failed_pks = {
            getattr(entry[0], "pk", None) for entry in failed_list if entry
        }
        delta_fields = _STEP_OUTPUT_FIELDS.get(step_name)
        for obj in output:
            pk = getattr(obj, "pk", None)
            if pk is None or pk in failed_pks:
                continue
            # Yeni ürünü ancak cap'e yer varsa eklemeye izin ver. Mevcut ürünlere
            # delta yazmaya devam — pipeline ortasında "bu ürünü gördük, sonraki
            # step'lerde de takip et" davranışı korunur.
            key = str(pk)
            is_new = key not in self.sample_evolution
            if is_new and len(self.sample_evolution) >= SAMPLE_EVOLUTION_CAP:
                continue
            delta = _extract_step_delta(obj, delta_fields)
            if not delta:
                continue
            entry = self.sample_evolution.setdefault(
                key, {"sku": getattr(obj, "sku", None), "steps": {}}
            )
            entry["steps"][step_name] = delta

    def _add_step(self, name, start=False, end=False, metadata=None,
                  remote_io=False):
        now = datetime.now(timezone.utc)
        if start:
            self.steps.append(
                {
                    "id": uuid.uuid4(),
                    "step_name": name,
                    "start_time": now,
                    "status": LogStepStatus.in_progress.value,
                    "metadata": metadata or {},
                    "remote_io": remote_io,
                }
            )
        elif end:
            for step in reversed(self.steps):
                if (
                    step["step_name"] == name
                    and step["status"] == LogStepStatus.in_progress.value
                ):
                    step["end_time"] = now
                    step["status"] = LogStepStatus.success.value
                    step["duration_ms"] = int(
                        (now - step["start_time"]).total_seconds() * 1000
                    )

    def add_exception(self, exc: Exception):
        tb = traceback.format_exc()
        exc_obj = {
            "id": uuid.uuid4(),
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback": tb,
        }
        self.exceptions.append(exc_obj)
        # If this flow has related step, update the step to FAILURE
        if self.steps:
            self.steps[-1]["status"] = LogStepStatus.failure.value
            self.steps[-1]["error"] = str(exc)
            self.steps[-1].setdefault("exceptions", []).append(exc_obj)

    def save(self):
        self.flow["ended_at"] = datetime.now(timezone.utc)
        aggregate = _build_flow_aggregate(self.steps)

        if not self.steps:
            flow_status = LogStepStatus.failure.value
        elif aggregate["failed_steps_count"] > 0:
            flow_status = LogStepStatus.failure.value
        else:
            flow_status = self.steps[-1]["status"]

        # Bir flow yalnızca GERÇEK iş yaptıysa log_flows'a yazılır:
        #   - exception, veya
        #   - python step hatası (status=failure, bir step exception fırlattı), veya
        #   - başarısız satır (record_failed_rows), veya
        #   - gönderilen satır (record_outbound -> outbound_payload).
        # Çıplak `remote_io` veya report'un `is_ok=False`'u TEK BAŞINA flow'u
        # anlamlı yapmaz — `is_ok` boş/başarılı çağrılarda bile False olabilen
        # güvenilmez bir sinyal (get_last_response Response döndürmezse), ve
        # `remote_io` polling/report adımlarında da set ediliyor; bu yüzden boş
        # koşular (Check Products, Get Cancelled Orders ...) gereksiz log
        # üretiyordu. Son-çalışma görünürlüğü heartbeat tablosuyla korunur.
        meaningful = (
            bool(self.exceptions)
            or any(
                step.get("status") == LogStepStatus.failure.value
                for step in self.steps
            )
            or aggregate["failed_rows_count"] > 0
            or any(
                (step.get("metadata") or {}).get("outbound_payload")
                for step in self.steps
            )
        )

        s3_key = f"logs/{self.flow['flow_name']}/{self.flow['transaction_id']}.json"

        log_flow_object = None
        step_models = []
        exception_models = []
        entity_events = []

        if meaningful:
            full_log_content = {
                **self.flow,
                "steps": self.steps,
                "exceptions": self.exceptions,
                "sample_evolution": self.sample_evolution,
            }
            self.s3_client.upload_object(s3_key, full_log_content)

            log_flow_object = LogFlowModel(
                id=self.flow["id"],
                transaction_id=str(self.flow["transaction_id"]),
                flow_name=self.flow["flow_name"],
                flow_author=self.flow["flow_author"],
                started_at=self.flow["started_at"],
                ended_at=self.flow["ended_at"],
                status=flow_status,
                s3_key=s3_key,
                total_steps=aggregate["total_steps"],
                failed_steps_count=aggregate["failed_steps_count"],
                failed_rows_count=aggregate["failed_rows_count"],
                reasons_summary=aggregate["reasons_summary"] or None,
            )

            for step in self.steps:
                if not _is_interesting_step(step):
                    continue  # boring success -> only in file log
                step_model = LogStepModel(
                    id=step["id"],
                    flow_id=self.flow["id"],
                    step_name=step["step_name"],
                    status=step["status"],
                    start_time=step["start_time"],
                    end_time=step.get("end_time"),
                    duration_ms=step.get("duration_ms"),
                    error_message=step.get("error"),
                    step_metadata=_summarize_step_metadata(step.get("metadata")),
                    remote_io=bool(step.get("remote_io")),
                )
                step_models.append(step_model)

                for exc in step.get("exceptions", []):
                    exception_models.append(
                        LogStepExceptionModel(
                            id=exc["id"],
                            step_id=step["id"],
                            type=exc["type"],
                            message=exc["message"],
                            traceback=exc["traceback"],
                            created_at=self.flow["ended_at"],
                        )
                    )

            entity_events = list(_build_entity_events(self.flow["id"], self.steps))

        heartbeat = LogFlowLastRunModel(
            flow_name=self.flow["flow_name"],
            last_run_at=self.flow["ended_at"],
            last_status=flow_status,
            last_transaction_id=str(self.flow["transaction_id"]),
            last_failed_rows_count=aggregate["failed_rows_count"],
            last_total_steps=aggregate["total_steps"],
            persisted=meaningful,
            last_s3_key=s3_key if meaningful else None,
        )

        self._save_to_db(
            log_flow_object, step_models, exception_models, entity_events, heartbeat
        )

    def _save_to_db(self, flow_obj, step_objs, exception_objs,
                    entity_event_objs=None, heartbeat=None):
        session = scoped_session(sessionmaker(bind=self.db_engine))
        try:
            # Heartbeat her koşuda upsert edilir (flow_name PK -> merge).
            if heartbeat is not None:
                session.merge(heartbeat)
            if flow_obj is not None:
                session.add(flow_obj)
                session.add_all(step_objs)
                if exception_objs:
                    session.add_all(exception_objs)
                if entity_event_objs:
                    # Flush parent rows first so FK constraint on
                    # log_entity_events.flow_id is satisfied when
                    # bulk_save_objects bypasses the unit-of-work flush.
                    session.flush()
                    session.bulk_save_objects(entity_event_objs)
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


class LocalStorageClient:
    def __init__(self):
        self.base_path = os.getenv("LOCAL_STORAGE_PATH", "./local_storage")
        os.makedirs(self.base_path, exist_ok=True)

    def _validate_credentials(self):
        pass

    def upload_object(self, key: str, content: dict):
        file_path = os.path.join(self.base_path, key)
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(content, f, indent=2, cls=UUIDEncoder)

    def download_object(self, key: str) -> dict:
        file_path = os.path.join(self.base_path, key)
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def delete_object(self, key: str) -> None:
        file_path = os.path.join(self.base_path, key)
        if os.path.exists(file_path):
            os.remove(file_path)


class S3Client:
    def __init__(self):
        self._validate_credentials()
        self.client = boto3.client("s3")
        self.bucket = os.getenv("S3_BUCKET_NAME", "default-bucket-name")

    def _validate_credentials(self):
        required_env_vars = {
            "AWS_ACCESS_KEY_ID": os.getenv("AWS_ACCESS_KEY_ID"),
            "AWS_SECRET_ACCESS_KEY": os.getenv("AWS_SECRET_ACCESS_KEY"),
            "AWS_REGION": os.getenv("S3_REGION_NAME"),
            "S3_BUCKET_NAME": os.getenv("S3_BUCKET_NAME"),
        }

        missing_vars = [
            name for name, value in required_env_vars.items() if value is None
        ]

        if missing_vars:
            raise ValueError(
                f"S3 Client initialization failed: missing AWS credentials: {', '.join(missing_vars)}"
            )

    def set_bucket(self, bucket_name: str):
        self.bucket = bucket_name
        return self

    def upload_object(self, key: str, content: dict):
        try:
            body = json.dumps(content, indent=2, cls=UUIDEncoder).encode("utf-8")
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=body,
                ContentType="application/json",
            )
        except Exception as e:
            print(f"[S3 Upload Error] {e}")
            raise

    def download_object(self, key: str) -> dict:
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        body = response["Body"].read().decode("utf-8")
        return json.loads(body)

    def delete_object(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


def create_storage_client():
    if os.getenv("USE_LOCAL_STORAGE", "").lower() in ("true", "1", "yes"):
        return LocalStorageClient()
    return S3Client()


FAILED_PRODUCTS_CAP = 500

# Metadata anahtarları bu listede ise DB'ye yazılmaz (sadece dosya logunda tutulur).
# Büyük satır listeleri DB'yi şişirmesin diye filtrelenir.
_DB_STRIPPED_METADATA_KEYS = ("failed_rows", "invalid_products")

_ERROR_CODE_PATTERN = re.compile(r"""['"]error_code['"]\s*:\s*['"]([^'"]+)""")


def _normalize_reason(reason) -> str:
    """
    Reason field'ını summary grouping için stabil bir string key'e çevirir.

    Girdi string, dict veya başka bir tipte olabilir — dict reason'lar
    (ör. Omnitron API error response) her SKU için farklı mesaj içerse
    de aynı hata türüne mapping yapmalı ki `reasons_summary` chip'leri
    anlamlı gruplanabilsin.

    Öncelik:
      - dict: `error_code` > `code` > `non_field_errors` başı > kısaltılmış json
      - str : olduğu gibi
      - list: her elemana ayrı normalize uygulanır (çağıran halleder)
      - diğer: `str(...)` + kısaltma
    """
    if isinstance(reason, str):
        # Bazı upstream yerler (ör. GetMappedProducts.update_and_check_product)
        # exception'ı `str(e)` olarak kaydediyor — orijinal dict bir Python
        # repr string'ine dönüşüyor. Grouping anlamlı kalsın diye error_code'u
        # regex ile geri yakalıyoruz; yakalayamazsak string olduğu gibi döner.
        match = _ERROR_CODE_PATTERN.search(reason)
        if match:
            return match.group(1)
        return reason
    if isinstance(reason, dict):
        if reason.get("error_code"):
            return str(reason["error_code"])
        if reason.get("code"):
            return str(reason["code"])
        nfe = reason.get("non_field_errors")
        if isinstance(nfe, list) and nfe:
            return str(nfe[0])[:120]
        if isinstance(nfe, str) and nfe:
            return nfe[:120]
        # Son çare: key sıralı JSON — aynı şekil tek chip olsun
        return json.dumps(reason, sort_keys=True, ensure_ascii=False)[:120]
    return str(reason)[:120]


def _count_reason(reasons_summary: dict, reason) -> None:
    """reason'ı normalize edip sayacı artırır; list ise her elemanı sayar."""
    if isinstance(reason, list):
        for r in reason:
            key = _normalize_reason(r)
            reasons_summary[key] = reasons_summary.get(key, 0) + 1
        return
    key = _normalize_reason(reason)
    reasons_summary[key] = reasons_summary.get(key, 0) + 1


def _is_interesting_step(step: dict) -> bool:
    """
    True if the step warrants its own DB row. Boring success steps (no failures,
    no exceptions, no remote I/O payload) only live in the S3/file log.
    """
    if step.get("status") != LogStepStatus.success.value:
        return True
    if step.get("exceptions"):
        return True
    if step.get("remote_io"):
        return True
    metadata = step.get("metadata") or {}
    if metadata.get("failed_count"):
        return True
    for key in _DB_STRIPPED_METADATA_KEYS:
        rows = metadata.get(key)
        if isinstance(rows, list) and rows:
            return True
    return False


_ENTITY_TYPE_BY_CONTENT_TYPE = {
    "product": "sku",
    "product_stock": "sku",
    "product_price": "sku",
    "productstock": "sku",
    "productprice": "sku",
    "productimage": "sku",
    "order": "order_number",
    "cancellation_request": "order_number",
}


def _build_entity_events(flow_id, steps):
    """
    Derives `LogEntityEventModel` rows from step metadata. Two sources:

    * `metadata.failed_rows` -> event_kind='failed' (reason in summary)
    * `metadata.outbound_payload` -> event_kind='sent' (per-step summary)

    Kept as a free function so `save()` stays readable and unit tests can feed
    arbitrary step dicts without instantiating LogService.
    """
    for step in steps:
        metadata = step.get("metadata") or {}
        step_name = step.get("step_name")

        for row in metadata.get("failed_rows", []) or []:
            if not isinstance(row, dict):
                continue
            content_type = row.get("content_type")
            entity_type = _ENTITY_TYPE_BY_CONTENT_TYPE.get(content_type, "sku")
            entity_id = row.get("sku") or row.get("pk")
            if entity_id is None:
                continue
            reason = row.get("reason") or row.get("reasons")
            yield LogEntityEventModel(
                flow_id=flow_id,
                entity_type=entity_type,
                entity_id=str(entity_id),
                step_name=step_name or "unknown",
                event_kind="failed",
                summary={"reason": reason} if reason else None,
            )

        for item in metadata.get("outbound_payload", []) or []:
            if not isinstance(item, dict):
                continue
            entity_id = item.get("entity_id")
            if entity_id is None:
                continue
            yield LogEntityEventModel(
                flow_id=flow_id,
                entity_type=item.get("entity_type") or "sku",
                entity_id=str(entity_id),
                step_name=step_name or "unknown",
                event_kind="sent",
                summary=item.get("summary"),
            )


def _build_flow_aggregate(steps: list) -> dict:
    """
    Computes flow-level aggregate counters surfaced on LogFlowModel so the log
    list UI can display a one-line summary without reading the file.
    """
    total_steps = len(steps)
    failed_steps_count = 0
    failed_rows_count = 0
    reasons_summary: dict = {}
    for step in steps:
        metadata = step.get("metadata") or {}
        is_python_failure = step.get("status") != LogStepStatus.success.value
        is_remote_failure = (
            step.get("remote_io")
            and metadata.get("is_ok") is False
        )
        if is_python_failure or is_remote_failure:
            failed_steps_count += 1
        failed_rows_count += int(metadata.get("failed_count") or 0)
        for key in _DB_STRIPPED_METADATA_KEYS:
            rows = metadata.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                reason = row.get("reason") or row.get("reasons") or "unknown"
                _count_reason(reasons_summary, reason)
    return {
        "total_steps": total_steps,
        "failed_steps_count": failed_steps_count,
        "failed_rows_count": failed_rows_count,
        "reasons_summary": reasons_summary,
    }


def _summarize_step_metadata(metadata):
    """
    Strips heavy row-level lists from step metadata before writing to DB.
    Full detail stays in the S3/file log. DB retains only summary counts plus
    an aggregated `reasons_summary` (reason -> count) so quick triage is
    possible without reading the file.
    """
    if not isinstance(metadata, dict):
        return metadata
    slim = {k: v for k, v in metadata.items() if k not in _DB_STRIPPED_METADATA_KEYS}
    for key in _DB_STRIPPED_METADATA_KEYS:
        rows = metadata.get(key)
        if not isinstance(rows, list):
            continue
        reasons_summary: dict = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            reason = row.get("reason") or row.get("reasons") or "unknown"
            _count_reason(reasons_summary, reason)
        if reasons_summary:
            slim.setdefault("reasons_summary", {}).update(reasons_summary)
    return slim


#: Fail edilen ilk N ürün için tam objeyi metadata'ya göm — operasyon sırasında
#: "MissingMappedAttributes" gibi bir hata gördüğünde neyin eksik olduğunu
#: anlayabilmek için ham ürün snapshot'u gerek. Cap düşük çünkü metadata
#: DB'ye de slim halde yazılıyor; full detay S3/file log'da zaten duruyor.
FAILED_SAMPLE_PAYLOAD_CAP = 5

#: Pipeline'da **başarılı** path'ten geçen ürünlerin step-by-step evolution'u
#: için cap — sample_evolution flow-level dict'e kaydedilir, sadece dosya
#: log'unda tutulur (DB'ye yazılmaz). Fail cap'inden bağımsız ve biraz daha
#: geniş: kullanıcı genelde "benim mapping yaptığım ürün nerede?" sorusuna
#: cevap arar; ilk 5'i kaçırmamak yetmez.
SAMPLE_EVOLUTION_CAP = 20


#: Her enrichment step'in output ürününde hangi field'ları delta olarak
#: kaydedeceğini belirler. Bilinmeyen step'te `None` → full snapshot.
#: Sayı tekrar eden ürün verisini engeller: pk+sku zaten flow-level
#: `sample_evolution` dict'inin key+entry'sinde duruyor, step delta
#: yalnızca kendi katkısını tutar.
_STEP_OUTPUT_FIELDS = {
    "get_mapped_products": ("mapped_attributes",),
    "get_product_stocks": ("productstock",),
    "get_product_prices": ("productprice",),
    "get_product_categories": ("category_nodes",),
    "get_product_images": ("productimage_set",),
    # Validate / batch-level step'ler ürünün durumunu değiştirmez →
    # evolution'a tekrar yazmaya gerek yok.
    "validate_products_for_boyner": (),
    "batch_to_fail": (),
    "batch_send_to_remote": (),
    "result_report": (),
    "process_product_batch_requests": (),
    "send_inserted_products": (),
    "send_updated_products": (),
}


def _extract_step_delta(obj, fields: Optional[tuple]) -> dict:
    """
    Bir objeden step'in kendi ilgilendiği alanları çıkarır.

    `fields` değerleri:
      - `None`  → step registry'de tanımsız → tam snapshot (geriye dönük)
      - `()`    → step ürünün durumunu değiştirmiyor → boş delta (yazılmaz)
      - tuple   → sadece belirtilen field'ları al
    """
    if fields is None:
        snap = _extract_sample_payload(obj) or {}
        # pk/sku flow-level entry'de zaten var; delta'ya koymayalım.
        snap.pop("pk", None)
        snap.pop("sku", None)
        return snap
    if not fields:
        return {}
    raw = {f: getattr(obj, f, None) for f in fields}
    cleaned = _jsonable(raw)
    if not isinstance(cleaned, dict):
        return {}
    return {k: v for k, v in cleaned.items() if v is not None}


def _jsonable(value, _depth: int = 0):
    """
    Rastgele bir objeyi JSON'a serileştirilebilir forma çevirir.

    Omnitron model objeleri (ör. IntegrationAction) genelde `__dict__` taşır;
    recursive olarak dict'e açıyoruz. Depth cap ile sonsuz döngü/aşırı
    nesting engellenir.
    """
    if _depth > 6:
        return str(value)[:200]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [_jsonable(v, _depth + 1) for v in value]
    if isinstance(value, tuple):
        return [_jsonable(v, _depth + 1) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v, _depth + 1) for k, v in value.items()}
    if hasattr(value, "__dict__"):
        return {
            k: _jsonable(v, _depth + 1)
            for k, v in vars(value).items()
            if not k.startswith("_")
        }
    return str(value)[:200]


def _extract_sample_payload(obj) -> Optional[dict]:
    """
    Ürün (veya benzeri) bir objeden log UI'nin drill-down'unda gerekli
    olacak key alanları çıkarır. Full JSON'u yazmıyoruz (DB şişer); sadece
    debug için en sık bakılan alanlar: sku/pk, mapped_attributes bloğu,
    stok/fiyat/kategori özeti.
    """
    if obj is None:
        return None
    raw: dict = {
        "pk": getattr(obj, "pk", None),
        "sku": getattr(obj, "sku", None),
        "base_code": getattr(obj, "base_code", None),
        "name": getattr(obj, "name", None),
        "attribute_set": getattr(obj, "attribute_set", None),
        "mapped_attributes": getattr(obj, "mapped_attributes", None),
        "productstock": getattr(obj, "productstock", None),
        "productprice": getattr(obj, "productprice", None),
        "category_nodes": getattr(obj, "category_nodes", None),
    }
    payload = _jsonable(raw)
    if isinstance(payload, dict):
        return {k: v for k, v in payload.items() if v is not None}
    return None


def _build_enrichment_metadata(input_count: int, output, cmd) -> dict:
    """
    Builds a metadata dict capturing per-row diagnostics for an enrichment step.

    Records input/output counts and the `failed_object_list` entries (pk, sku,
    content_type, reason) for each object the command flagged as failed.

    İlk `FAILED_SAMPLE_PAYLOAD_CAP` fail kaydı için ürünün
    `sample_payload` alanı da eklenir — "hangi alanlar eksik?" sorusuna
    log UI'dan drill-down ile cevap verebilmek için gerekli.

    Başarılı output ürünlerinin step-by-step evolution'u artık flow-level
    `LogService.sample_evolution` dict'inde tutuluyor (pk/sku tekrarı yok).
    """
    output_count = len(output) if output is not None else 0
    failed_list = getattr(cmd, "failed_object_list", None) or []
    failed_rows = []
    for idx, entry in enumerate(failed_list):
        obj = entry[0] if len(entry) > 0 else None
        content_type = entry[1] if len(entry) > 1 else None
        reason = entry[2] if len(entry) > 2 else None
        row = {
            "pk": getattr(obj, "pk", None),
            "sku": getattr(obj, "sku", None),
            "content_type": content_type,
            # reason'ı raw bırak — dict ise (Omnitron API error) downstream
            # `_normalize_reason` error_code üzerinden anlamlı chip grupları
            # üretir. `str(reason)` her SKU'yu farklı key yapardı.
            "reason": _jsonable(reason) if reason is not None else None,
        }
        if idx < FAILED_SAMPLE_PAYLOAD_CAP:
            sample = _extract_sample_payload(obj)
            if sample:
                row["sample_payload"] = sample
        failed_rows.append(row)

    return {
        "input_count": input_count,
        "output_count": output_count,
        "failed_count": len(failed_rows),
        "failed_rows": failed_rows[:FAILED_PRODUCTS_CAP],
    }
