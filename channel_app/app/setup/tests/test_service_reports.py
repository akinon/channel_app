"""Setup flows must handle the error reports channel commands return.

`create_report` returns a list of ErrorReportDto; older channel commands may
still return a single report. Every setup flow used to call `report.is_ok` on
whatever came back and failed with "'list' object has no attribute 'is_ok'".
"""
import os
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# --- settings bootstrap (before importing channel_app modules) ---
_stub = types.ModuleType("channel_app_test_integration_stub")
_stub.OmnitronIntegration = object
_stub.ChannelIntegration = object
sys.modules.setdefault("channel_app_test_integration_stub", _stub)
os.environ.setdefault("OMNITRON_MODULE", "channel_app_test_integration_stub")
os.environ.setdefault("CHANNEL_MODULE", "channel_app_test_integration_stub")

from channel_app.app.setup import service as setup_service  # noqa: E402
from channel_app.core.data import ErrorReportDto  # noqa: E402
from channel_app.logs.services import LogService  # noqa: E402

OK = ErrorReportDto(action_content_type="batchrequest", action_object_id=1,
                    modified_date="", error_code="ok", is_ok=True)
FAILED = ErrorReportDto(action_content_type="batchrequest", action_object_id=1,
                        modified_date="", error_code="failed", is_ok=False)


class QuietLogService(LogService):
    """LogService without a database or storage behind it."""

    def __init__(self):
        self.flow = {}
        self.steps = []
        self.exceptions = []
        self.sample_evolution = {}
        self.s3_client = MagicMock()
        self.db_engine = MagicMock()
        self._save_to_db = MagicMock()


class FakeOmnitron:
    def __init__(self):
        self.calls = []
        self.batch_request = SimpleNamespace(pk=1, local_batch_id="L1")

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def do_action(self, key, **kwargs):
        self.calls.append((key, kwargs.get("objects")))
        if key == "get_category_ids":
            return [SimpleNamespace(remote_id="r1", object_id=1)]
        if key == "get_leaf_category_node_ids":
            return [SimpleNamespace(pk=1)]
        if key == "create_or_update_channel_attribute":
            return [SimpleNamespace(pk=5)]
        return None

    def reported(self, key):
        return [objects for called, objects in self.calls if called == key]


class FakeChannel:
    channel = SimpleNamespace(pk=1)

    def __init__(self, reports):
        self.reports = reports

    def __call__(self, *args, **kwargs):
        return self

    def do_action(self, key, **kwargs):
        if key == "get_category_tree_and_nodes":
            return SimpleNamespace(), self.reports, None
        if key == "get_category_attributes":
            return SimpleNamespace(attributes=[]), self.reports, None
        if key == "get_attributes":
            return [], self.reports, None
        raise AssertionError(key)


FLOWS = {
    "category tree": ("create_or_update_category_tree_and_nodes", True),
    "category attributes": ("create_or_update_category_attributes", False),
    "attributes": ("create_or_update_attributes", True),
    "bulk attributes": ("bulk_create_or_update_attributes", False),
}

# reports returned by the channel -> (reports opened when only failures are
# logged, reports opened when successes are logged too)
CASES = {
    "list with ok and failed": ([OK, FAILED], [FAILED], [OK, FAILED]),
    "single failed report (older commands)": (FAILED, [FAILED], [FAILED]),
    "single ok report (older commands)": (OK, [], [OK]),
    "empty list": ([], [], []),
    "no report": (None, [], []),
}


class TestSetupFlowsHandleReportLists(unittest.TestCase):
    def run_flow(self, method, reports, is_success_log):
        omnitron = FakeOmnitron()
        with patch.object(setup_service, "OmnitronIntegration", omnitron), \
                patch.object(setup_service, "ChannelIntegration", FakeChannel(reports)), \
                patch.object(setup_service, "LogService", QuietLogService):
            getattr(setup_service.SetupService(), method)(is_success_log=is_success_log)
        return omnitron

    def test_every_flow_and_report_shape(self):
        for flow, (method, sends_events) in FLOWS.items():
            for case, (reports, failures_only, with_success) in CASES.items():
                for is_success_log, expected in ((False, failures_only), (True, with_success)):
                    with self.subTest(flow=flow, case=case, is_success_log=is_success_log):
                        omnitron = self.run_flow(method, reports, is_success_log)
                        self.assertEqual(omnitron.reported("create_error_report"), expected)
                        events = omnitron.reported("create_operational_event")
                        self.assertEqual(len(events), len(expected) if sends_events else 0)


if __name__ == "__main__":
    unittest.main()
