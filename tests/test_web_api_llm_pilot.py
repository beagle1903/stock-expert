"""Read-only LLM pilot web API (GitHub issue #66 step 4).

Seeds real temporary SQLite databases through the step 3 publication and
review paths (fake runner, no network) and checks the loaders and HTTP routes.
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from urllib.error import HTTPError
from urllib.request import urlopen

from stock_expert.config import Settings
from stock_expert.database import connect, get_strategy_pilot_baskets
from stock_expert.llm_pilot_api import (
    LLM_PILOT_SESSION_LIMIT,
    LlmPilotNotFound,
    load_llm_pilot,
    load_llm_run,
    parse_run_id,
)
from stock_expert.llm_strategy import PROMPT_VERSION
from stock_expert.pilot import llm_pilot_name
from stock_expert.services import generate_picks, llm_shadow_pilot_output, review_output
from stock_expert.web_api import RoutineApiServer
from tests.test_llm_shadow_pilot import (
    API_KEY,
    MODEL_A,
    MODEL_B,
    SIGNAL_DATE,
    TRADE_DATE,
    FakeRunner,
    LlmShadowPilotTestCase,
)

PILOT_A = llm_pilot_name(MODEL_A, PROMPT_VERSION)
PILOT_B = llm_pilot_name(MODEL_B, PROMPT_VERSION)


class LlmPilotApiTestCase(LlmShadowPilotTestCase):
    def _http_get(self, settings: Settings, path: str) -> tuple[int, dict]:
        server = RoutineApiServer(("127.0.0.1", 0), settings, settings.data_dir)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = int(server.server_port)
            try:
                with urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                return error.code, json.load(error)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def _run_id(self, settings: Settings, snapshot_id: int, model: str = MODEL_A) -> int:
        with connect(settings) as conn:
            row = conn.execute(
                "SELECT id FROM llm_strategy_runs WHERE signal_snapshot_id = ? AND model_id = ?",
                (snapshot_id, model),
            ).fetchone()
        return int(row["id"])

    def _table_counts(self, settings: Settings) -> dict[str, int]:
        tables = (
            "llm_strategy_runs",
            "strategy_pilot_state",
            "strategy_pilot_picks",
            "strategy_pilot_sessions",
            "picks",
            "review_runs",
            "snapshot_runs",
        )
        with connect(settings) as conn:
            return {table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in tables}


class LlmPilotLoaderTests(LlmPilotApiTestCase):
    def test_empty_state_is_explicit(self) -> None:
        settings = self._settings("api_empty")

        payload = load_llm_pilot(settings)

        self.assertEqual(payload["pilots"], [])
        self.assertIsNone(payload["selectedPilot"])
        self.assertIsNone(payload["evidence"])
        self.assertEqual(payload["sessions"], [])
        self.assertEqual(payload["sessionLimit"], LLM_PILOT_SESSION_LIMIT)
        status, body = self._http_get(settings, "/api/llm-pilot")
        self.assertEqual(status, 200)
        self.assertEqual(body["llmPilot"]["pilots"], [])
        self.assertIsNone(body["llmPilot"]["selectedPilot"])

    def test_bucketed_pilot_is_not_listed(self) -> None:
        settings = self._settings("api_bucketed_only")
        self._seed(settings)
        generate_picks(settings, SIGNAL_DATE)

        self.assertEqual(load_llm_pilot(settings)["pilots"], [])

    def test_awaiting_review_session_and_read_path_writes_nothing(self) -> None:
        settings = self._settings("api_awaiting")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        before = self._table_counts(settings)

        payload = load_llm_pilot(settings)
        detail = load_llm_run(settings, payload["sessions"][0]["runId"])

        self.assertEqual(self._table_counts(settings), before)
        self.assertEqual(payload["selectedPilot"], PILOT_A)
        self.assertEqual(
            payload["pilots"],
            [
                {
                    "name": PILOT_A,
                    "modelId": MODEL_A,
                    "promptVersion": PROMPT_VERSION,
                    "status": "active",
                    "startedSignalDate": SIGNAL_DATE.isoformat(),
                    "isConfigured": True,
                }
            ],
        )
        [session] = payload["sessions"]
        self.assertEqual(session["signalSnapshotId"], self._snapshot_id(settings))
        self.assertEqual(session["signalDate"], SIGNAL_DATE.isoformat())
        self.assertEqual(session["targetTradeDate"], TRADE_DATE.isoformat())
        self.assertIsNone(session["reviewDate"])
        self.assertEqual(session["runStatus"], "ok")
        self.assertIsNone(session["reusedFromRunId"])
        self.assertEqual(session["pairStatus"], "awaiting_review")
        self.assertIsNone(session["quant"]["avgReturn"])
        self.assertFalse(session["quant"]["isComplete"])
        self.assertEqual(session["quant"]["pickCount"], session["llm"]["pickCount"])
        self.assertEqual(payload["evidence"]["sessions"], 0)
        self.assertIsNone(detail["reviewDate"])
        self.assertTrue(all(pick["returnPct"] is None and pick["won"] is None for pick in detail["llmPicks"]))

    def test_evidence_matches_the_cli_report_and_completes_the_session(self) -> None:
        settings = self._settings("api_complete")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        self._seed_review_day(settings)
        review_output(settings, TRADE_DATE)

        payload = load_llm_pilot(settings)
        report = json.loads(llm_shadow_pilot_output(settings, SIGNAL_DATE))["evidence"]

        evidence = payload["evidence"]
        self.assertEqual(evidence["startedSignalDate"], report["started_signal_date"])
        self.assertEqual(evidence["sessions"], report["sessions"])
        self.assertEqual(evidence["sessions"], 1)
        self.assertEqual(evidence["llmSessionWins"], report["llm_session_wins"])
        self.assertEqual(evidence["quantCompoundedReturn"], report["quant_compounded_return"])
        self.assertEqual(evidence["llmCompoundedReturn"], report["llm_compounded_return"])
        self.assertEqual(evidence["compoundedEdge"], report["compounded_edge"])
        self.assertEqual(evidence["incompleteSessions"], report["incomplete_sessions"])
        self.assertEqual(evidence["unpairedSessions"], report["unpaired_sessions"])
        [session] = payload["sessions"]
        self.assertEqual(session["pairStatus"], "complete")
        self.assertEqual(session["reviewDate"], TRADE_DATE.isoformat())
        self.assertTrue(session["quant"]["isComplete"])
        self.assertTrue(session["llm"]["isComplete"])
        self.assertAlmostEqual(session["quant"]["avgReturn"], report["quant_compounded_return"], places=6)
        self.assertAlmostEqual(session["llm"]["avgReturn"], report["llm_compounded_return"], places=6)

    def test_invalid_run_is_listed_as_unpaired(self) -> None:
        settings = self._settings("api_unpaired")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("invalid"))

        [session] = load_llm_pilot(settings)["sessions"]
        self.assertEqual(session["runStatus"], "invalid")
        self.assertEqual(session["pairStatus"], "unpaired")
        self.assertIsNone(session["llm"])
        self.assertIsNotNone(session["quant"])

        self._seed_review_day(settings)
        review_output(settings, TRADE_DATE)
        payload = load_llm_pilot(settings)
        [session] = payload["sessions"]
        self.assertEqual(session["pairStatus"], "unpaired")
        self.assertEqual(session["reviewDate"], TRADE_DATE.isoformat())
        self.assertTrue(session["quant"]["isComplete"])
        self.assertEqual(payload["evidence"]["unpairedSessions"], 1)
        self.assertEqual(payload["evidence"]["sessions"], 0)

    def test_superseded_unreviewed_same_day_snapshot_is_hidden(self) -> None:
        settings = self._settings("api_orphan")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        first_snapshot = self._snapshot_id(settings)

        second_snapshot = self._reimport_signal_day(settings, bump=0.9)
        self._publish(settings, runner=FakeRunner("ok"))

        # The first snapshot's unreviewed baskets are still stored ...
        self.assertTrue(get_strategy_pilot_baskets(settings, first_snapshot, pilot_name=PILOT_A))
        # ... but only the latest same-day snapshot is listed.
        sessions = load_llm_pilot(settings)["sessions"]
        self.assertEqual([row["signalSnapshotId"] for row in sessions], [second_snapshot])
        # Its run detail stays addressable by id and is labelled superseded.
        self.assertTrue(load_llm_run(settings, self._run_id(settings, first_snapshot))["superseded"])
        self.assertFalse(load_llm_run(settings, self._run_id(settings, second_snapshot))["superseded"])

    def test_unreviewed_snapshot_after_a_reviewed_signal_date_is_hidden(self) -> None:
        settings = self._settings("api_after_review")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        reviewed_snapshot = self._snapshot_id(settings)
        self._seed_review_day(settings)
        review_output(settings, TRADE_DATE)

        late_snapshot = self._reimport_signal_day(settings, bump=0.9)
        self._publish(settings, runner=FakeRunner("ok"))
        self.assertTrue(get_strategy_pilot_baskets(settings, late_snapshot, pilot_name=PILOT_A))

        sessions = load_llm_pilot(settings)["sessions"]
        self.assertEqual([row["signalSnapshotId"] for row in sessions], [reviewed_snapshot])
        self.assertEqual(sessions[0]["pairStatus"], "complete")
        self.assertTrue(load_llm_run(settings, self._run_id(settings, late_snapshot))["superseded"])
        self.assertFalse(load_llm_run(settings, self._run_id(settings, reviewed_snapshot))["superseded"])

    def test_superseded_snapshot_without_llm_publication_hides_the_old_run(self) -> None:
        settings = self._settings("api_orphan_quant")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        self._reimport_signal_day(settings, bump=0.9)
        generate_picks(settings, SIGNAL_DATE)  # quant-only publication of the new snapshot

        self.assertEqual(load_llm_pilot(settings)["sessions"], [])

    def test_reused_run_reports_its_source(self) -> None:
        settings = self._settings("api_reused")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        first_run = self._run_id(settings, self._snapshot_id(settings))
        self._reimport_signal_day(settings)  # identical prompt: the answer is copied
        _, shadow = self._publish(settings, runner=FakeRunner("ok"))
        self.assertEqual(shadow.outcome, "reused")

        [session] = load_llm_pilot(settings)["sessions"]
        self.assertEqual(session["reusedFromRunId"], first_run)
        self.assertEqual(load_llm_run(settings, session["runId"])["reusedFromRunId"], first_run)

    def test_selection_rules(self) -> None:
        settings_a = self._settings("api_selection")
        settings_b = replace(settings_a, llm_model=MODEL_B)
        settings_other = replace(settings_a, llm_model="test/model-c:free")
        self._seed(settings_a)
        self._publish(settings_a, runner=FakeRunner("ok"))
        self._publish(settings_b, runner=FakeRunner("invalid"))

        payload_b = load_llm_pilot(settings_b)
        self.assertEqual(payload_b["selectedPilot"], PILOT_B)
        self.assertEqual({pilot["name"] for pilot in payload_b["pilots"]}, {PILOT_A, PILOT_B})
        self.assertEqual(
            {pilot["name"]: pilot["isConfigured"] for pilot in payload_b["pilots"]},
            {PILOT_A: False, PILOT_B: True},
        )
        self.assertEqual(load_llm_pilot(settings_a)["selectedPilot"], PILOT_A)
        explicit = load_llm_pilot(settings_b, PILOT_A)
        self.assertEqual(explicit["selectedPilot"], PILOT_A)
        self.assertEqual([row["runStatus"] for row in explicit["sessions"]], ["ok"])

        # No configured pilot: the most recently started one (ties by name).
        with connect(settings_a) as conn:
            conn.execute(
                "UPDATE strategy_pilot_state SET started_signal_date = '2026-11-17' WHERE pilot_name = ?",
                (PILOT_A,),
            )
        unconfigured = load_llm_pilot(settings_other)
        self.assertEqual(unconfigured["selectedPilot"], PILOT_B)
        self.assertFalse(any(pilot["isConfigured"] for pilot in unconfigured["pilots"]))

        with self.assertRaises(LlmPilotNotFound):
            load_llm_pilot(settings_a, "llm-rerank:unknown:rerank-v1")

    def test_run_detail_fields_and_hidden_request_data(self) -> None:
        settings = self._settings("api_detail")
        self._seed(settings)
        picks, _ = self._publish(settings, runner=FakeRunner("ok"))
        returns = self._seed_review_day(settings)
        review_output(settings, TRADE_DATE)
        snapshot_id = self._snapshot_id(settings)
        run_id = self._run_id(settings, snapshot_id)

        detail = load_llm_run(settings, run_id)
        assert detail is not None

        self.assertEqual(detail["runId"], run_id)
        self.assertEqual(detail["pilotName"], PILOT_A)
        self.assertEqual(detail["modelId"], MODEL_A)
        self.assertEqual(detail["promptVersion"], PROMPT_VERSION)
        self.assertTrue(detail["promptHash"])
        self.assertEqual(detail["status"], "ok")
        self.assertTrue(detail["createdAt"])
        self.assertEqual(detail["signalSnapshotId"], snapshot_id)
        self.assertEqual(detail["signalDate"], SIGNAL_DATE.isoformat())
        self.assertEqual(detail["targetTradeDate"], TRADE_DATE.isoformat())
        self.assertEqual(detail["reviewDate"], TRADE_DATE.isoformat())
        self.assertEqual(
            (detail["promptTokens"], detail["completionTokens"], detail["costUsd"], detail["latencyMs"]),
            (900, 120, 0.0015, 2100),
        )
        self.assertEqual(detail["finishReason"], "stop")
        self.assertIsNone(detail["attempts"])
        self.assertIsNone(detail["reusedFromRunId"])
        self.assertFalse(detail["superseded"])
        self.assertIsNone(detail["errorMessage"])
        self.assertEqual(detail["reasoningText"], "PRIVATE REASONING TEXT")
        self.assertEqual([pick["rank"] for pick in detail["llmPicks"]], list(range(1, len(picks) + 1)))
        for pick in detail["llmPicks"]:
            self.assertEqual(pick["rationale"], "fits")
            self.assertEqual(detail["candidateTickers"][pick["candidateRank"] - 1], pick["ticker"])
            self.assertIsInstance(pick["quantScore"], float)
            self.assertAlmostEqual(pick["returnPct"], returns[pick["ticker"]], places=4)
            self.assertIsInstance(pick["won"], bool)
        self.assertEqual([row["ticker"] for row in detail["quantControl"]], [pick.ticker for pick in picks])
        self.assertEqual(
            [row["selectionRank"] for row in detail["quantControl"]], list(range(1, len(picks) + 1))
        )

        text = json.dumps(detail)
        for hidden in ("raw_response", "rawResponse", "messages", "request_params", "requestParams", API_KEY):
            self.assertNotIn(hidden, text)
        with connect(settings) as conn:
            params = json.loads(
                conn.execute("SELECT request_params_json FROM llm_strategy_runs WHERE id = ?", (run_id,)).fetchone()[0]
            )
        for message in params["messages"]:
            self.assertNotIn(message["content"], text)

    def test_error_run_detail_has_no_picks(self) -> None:
        settings = self._settings("api_error")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("error"))
        detail = load_llm_run(settings, self._run_id(settings, self._snapshot_id(settings)))

        self.assertEqual(detail["status"], "error")
        self.assertEqual(detail["errorMessage"], "error answer")
        self.assertEqual(detail["llmPicks"], [])
        self.assertTrue(detail["quantControl"])

    def test_unknown_run_and_run_id_parsing(self) -> None:
        settings = self._settings("api_unknown_run")
        self.assertIsNone(load_llm_run(settings, 999))
        for text in ("abc", "0", "-1", "01", "1.5", ""):
            self.assertIsNone(parse_run_id(text), text)
        self.assertEqual(parse_run_id("12"), 12)

    def test_malformed_stored_json_and_bool_ids_degrade_safely(self) -> None:
        settings = self._settings("api_malformed")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        snapshot_id = self._snapshot_id(settings)
        run_id = self._run_id(settings, snapshot_id)
        with connect(settings) as conn:
            row = dict(conn.execute("SELECT * FROM llm_strategy_runs WHERE id = ?", (run_id,)).fetchone())
            conn.execute("DROP TRIGGER llm_strategy_runs_immutable")
            conn.execute(
                """
                UPDATE llm_strategy_runs
                SET candidate_tickers_json = 'not json', parsed_picks_json = '{"a": 1}',
                    request_params_json = ?
                WHERE id = ?
                """,
                (json.dumps({"client": {"attempts": True, "reused_from_run_id": False}}), run_id),
            )
        self.assertTrue(row["parsed_picks_json"])

        detail = load_llm_run(settings, run_id)

        self.assertEqual(detail["candidateTickers"], [])
        self.assertEqual(detail["llmPicks"], [])
        self.assertIsNone(detail["attempts"])
        self.assertIsNone(detail["reusedFromRunId"])
        self.assertIsNone(load_llm_pilot(settings)["sessions"][0]["reusedFromRunId"])


class LlmPilotHttpTests(LlmPilotApiTestCase):
    def test_http_routes(self) -> None:
        settings = self._settings("api_http")
        self._seed(settings)
        self._publish(settings, runner=FakeRunner("ok"))
        run_id = self._run_id(settings, self._snapshot_id(settings))

        status, body = self._http_get(settings, "/api/llm-pilot")
        self.assertEqual(status, 200)
        self.assertEqual(body["llmPilot"]["selectedPilot"], PILOT_A)
        self.assertEqual(body["llmPilot"]["sessions"][0]["runId"], run_id)

        status, body = self._http_get(settings, f"/api/llm-pilot?pilot={PILOT_A.replace(':', '%3A').replace('/', '%2F')}")
        self.assertEqual(status, 200)
        self.assertEqual(body["llmPilot"]["selectedPilot"], PILOT_A)

        status, body = self._http_get(settings, f"/api/llm-pilot/runs/{run_id}")
        self.assertEqual(status, 200)
        self.assertEqual(body["llmRun"]["runId"], run_id)
        self.assertNotIn("rawResponse", body["llmRun"])

        for path, message in (
            ("/api/llm-pilot?pilot=llm-rerank%3Anope%3Arerank-v1", "LLM pilot not found."),
            ("/api/llm-pilot/runs/999", "LLM run not found."),
            ("/api/llm-pilot/runs/abc", "LLM run not found."),
            ("/api/llm-pilot/runs/", "LLM run not found."),
        ):
            status, body = self._http_get(settings, path)
            self.assertEqual(status, 404, path)
            self.assertEqual(body, {"error": message})
