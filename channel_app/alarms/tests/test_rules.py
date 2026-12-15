"""Alarm rules: stale / never-run, failing and rejected-rows alarms, config."""
import unittest
from datetime import datetime, timedelta, timezone

from channel_app.alarms.config import AlarmConfig, AlarmConfigError, load_alarm_config
from channel_app.alarms.rules import FlowRun, RejectedRun, evaluate

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def run(name, minutes_ago, status="SUCCESS", tx="tx-1"):
    return FlowRun(
        flow_name=name,
        last_run_at=NOW - timedelta(minutes=minutes_ago),
        last_status=status,
        last_transaction_id=tx,
    )


def rejected(name, count, minutes_ago=5, reasons=None, tx="tx-r"):
    return RejectedRun(
        flow_name=name,
        failed_rows_count=count,
        reasons_summary=reasons,
        transaction_id=tx,
        started_at=NOW - timedelta(minutes=minutes_ago),
    )


def by_type(alarms, alarm_type):
    return [a for a in alarms if a.type == alarm_type]


class TestStaleFlows(unittest.TestCase):
    config = AlarmConfig(stale_flows={"Insert Products": 120, "Update Stocks": 30})

    def test_silent_longer_than_max_silence_is_critical(self):
        alarms = evaluate([run("Insert Products", 121), run("Update Stocks", 10)],
                          [], self.config, NOW)
        stale = by_type(alarms, "stale")
        self.assertEqual([a.flow_name for a in stale], ["Insert Products"])
        self.assertEqual(stale[0].severity, "critical")
        self.assertEqual(stale[0].details["max_silence_minutes"], 120)
        self.assertEqual(stale[0].details["silent_minutes"], 121)

    def test_exactly_at_the_limit_is_not_stale(self):
        self.assertEqual(
            by_type(evaluate([run("Insert Products", 120)], [], self.config, NOW), "stale"),
            [],
        )

    def test_monitored_flow_that_never_ran_is_a_warning(self):
        alarms = evaluate([run("Insert Products", 1)], [], self.config, NOW)
        never = by_type(alarms, "never_ran")
        self.assertEqual([a.flow_name for a in never], ["Update Stocks"])
        self.assertEqual(never[0].severity, "warning")
        self.assertIsNone(never[0].last_run_at)

    def test_unmonitored_flows_never_go_stale(self):
        alarms = evaluate([run("Fetch Orders", 10_000)], [], AlarmConfig(), NOW)
        self.assertEqual(alarms, [])


class TestFailingFlows(unittest.TestCase):
    def test_last_run_failed_is_critical_with_log_link(self):
        """Carries the transaction id so the UI can open the failed run."""
        alarms = evaluate([run("Insert Products", 3, status="FAILURE", tx="tx-9"),
                           run("Update Prices", 3)], [], AlarmConfig(), NOW)
        failing = by_type(alarms, "failing")
        self.assertEqual([a.flow_name for a in failing], ["Insert Products"])
        self.assertEqual(failing[0].severity, "critical")
        self.assertEqual(failing[0].transaction_id, "tx-9")


class TestRejectedRows(unittest.TestCase):
    def test_threshold_window_and_top_reasons(self):
        config = AlarmConfig(rejected_window_minutes=60, rejected_threshold=3)
        runs = [
            rejected("Insert Products", 2, minutes_ago=50,
                     reasons={"barcode": 2}, tx="old"),
            rejected("Insert Products", 2, minutes_ago=5,
                     reasons={"barcode": 1, "price": 1}, tx="new"),
            rejected("Insert Products", 9, minutes_ago=61, reasons={"ignored": 9}),
            rejected("Update Stocks", 2, minutes_ago=5),
        ]
        heartbeats = [run("Insert Products", 4), run("Update Stocks", 4)]
        alarms = by_type(evaluate(heartbeats, runs, config, NOW), "rejected_rows")

        self.assertEqual([a.flow_name for a in alarms], ["Insert Products"])
        alarm = alarms[0]
        self.assertEqual(alarm.severity, "warning")
        self.assertEqual(alarm.details["rejected_count"], 4)
        self.assertEqual(alarm.details["window_minutes"], 60)
        self.assertEqual(alarm.transaction_id, "new")
        self.assertEqual(alarm.details["top_reasons"],
                         [{"reason": "barcode", "count": 3}, {"reason": "price", "count": 1}])

    def test_default_threshold_is_one_rejected_row(self):
        alarms = evaluate([], [rejected("Update Prices", 1)], AlarmConfig(), NOW)
        self.assertEqual([a.type for a in alarms], ["rejected_rows"])

    def test_top_reasons_are_capped_at_three(self):
        reasons = {"a": 5, "b": 4, "c": 3, "d": 2}
        alarm = evaluate([], [rejected("X", 14, reasons=reasons)], AlarmConfig(), NOW)[0]
        self.assertEqual([r["reason"] for r in alarm.details["top_reasons"]], ["a", "b", "c"])


class TestOrdering(unittest.TestCase):
    def test_critical_first_then_oldest_run(self):
        """The API returns alarms in this order."""
        config = AlarmConfig(stale_flows={"A": 10, "N": 10})
        alarms = evaluate(
            [run("A", 30), run("B", 5, status="FAILURE"), run("C", 1)],
            [rejected("C", 1)],
            config,
            NOW,
        )
        self.assertEqual(
            [(a.severity, a.type, a.flow_name) for a in alarms],
            [
                ("critical", "stale", "A"),
                ("critical", "failing", "B"),
                ("warning", "never_ran", "N"),
                ("warning", "rejected_rows", "C"),
            ],
        )

    def test_naive_now_is_rejected(self):
        with self.assertRaises(ValueError):
            evaluate([], [], AlarmConfig(), datetime(2026, 12, 14, 12, 0))


class TestConfig(unittest.TestCase):

    def test_defaults(self):
        config = load_alarm_config({})
        self.assertEqual(dict(config.stale_flows), {})
        self.assertEqual(config.rejected_window_minutes, 60)
        self.assertEqual(config.rejected_threshold, 1)

    def test_reads_env(self):
        config = load_alarm_config({
            "ALARM_STALE_FLOWS": '{"Insert Products": 120, "Update Stocks": 30}',
            "ALARM_REJECTED_WINDOW_MINUTES": "15",
            "ALARM_REJECTED_THRESHOLD": "5",
        })
        self.assertEqual(dict(config.stale_flows),
                         {"Insert Products": 120, "Update Stocks": 30})
        self.assertEqual(config.rejected_window_minutes, 15)
        self.assertEqual(config.rejected_threshold, 5)

    def test_invalid_values_fail_with_a_clear_message(self):
        cases = {
            "ALARM_STALE_FLOWS": ["{not json", "[1]", '{"A": -5}', '{"A": "x"}',
                                  '{"": 5}', '{"A": true}'],
            "ALARM_REJECTED_WINDOW_MINUTES": ["0", "abc"],
            "ALARM_REJECTED_THRESHOLD": ["0", "-1"],
        }
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    with self.assertRaises(AlarmConfigError) as ctx:
                        load_alarm_config({name: value})
                    self.assertIn(name, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()


class TestAlarmServiceReadsLogTables(unittest.TestCase):
    """AlarmService only reads the log tables and feeds the rules."""

    def test_maps_rows_and_filters_window(self):
        import uuid
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from channel_app.alarms.services import AlarmService
        from channel_app.database.models import LogFlowLastRunModel

        tx = uuid.uuid4()
        heartbeat = SimpleNamespace(flow_name="Insert Products",
                                    last_run_at=NOW - timedelta(minutes=1),
                                    last_status="FAILURE", last_transaction_id=tx)
        flow = SimpleNamespace(flow_name="Insert Products", failed_rows_count=2,
                               reasons_summary={"barcode": 2}, transaction_id=tx,
                               started_at=NOW - timedelta(minutes=2))
        session = MagicMock()

        def query(*entities):
            q = MagicMock()
            rows = [heartbeat] if entities[0] is LogFlowLastRunModel else [flow]
            q.all.return_value = rows
            q.filter.return_value.all.return_value = rows
            return q

        session.query.side_effect = query
        alarms = AlarmService(AlarmConfig()).get_active_alarms(session, now=NOW)

        self.assertEqual([a.type for a in alarms], ["failing", "rejected_rows"])
        self.assertEqual(alarms[0].transaction_id, str(tx))
        self.assertEqual(AlarmService.count_by_severity(alarms),
                         {"critical": 1, "warning": 1})
