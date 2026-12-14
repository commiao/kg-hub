"""Stage snapshots use actual pinned Graphiti node types and resolver helpers."""

from datetime import datetime, timezone
from contextlib import closing
import importlib.util
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from utils.graphiti_stage_adapter import (
    StageArtifactStore, extract_nodes_with_snapshot, load_extracted_nodes,
    resolve_nodes_with_candidate_snapshot,
    extract_and_resolve_edges_with_snapshot, extract_attributes_with_snapshot,
    commit_episode_with_receipt, inspect_graph_commit_materialization,
    inspect_started_graph_commit,
)

HAS_GRAPHITI = importlib.util.find_spec("graphiti_core") is not None


class StageStoreBoundaryTests(unittest.TestCase):
    def test_artifact_lookup_does_not_wait_for_another_writer(self):
        with tempfile.TemporaryDirectory() as temp:
            store = StageArtifactStore(Path(temp) / "stages.sqlite3")
            identity = ("source", "sid", "op", "input")
            store.save_or_load(*identity, "existing", {"value": 1})
            original_connect = sqlite3.connect

            def short_timeout(*args, **kwargs):
                return original_connect(*args, **{**kwargs, "timeout": 0.05})

            with closing(original_connect(store.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                with patch("utils.graphiti_stage_adapter.sqlite3.connect",
                           side_effect=short_timeout):
                    self.assertEqual(store.save_or_load(*identity, "existing"), {"value": 1})
                    self.assertIsNone(store.save_or_load(*identity, "missing"))
                    with self.assertRaisesRegex(RuntimeError, "input drift"):
                        store.save_or_load("source", "sid", "op", "changed", "existing")
                    with self.assertRaises(sqlite3.OperationalError):
                        store.save_or_load(*identity, "new", {"value": 2})
            self.assertEqual(store.save_or_load(*identity, "new", {"value": 2}),
                             {"value": 2})
            with closing(original_connect(store.path)) as db:
                with db:
                    db.execute("UPDATE graphiti_stage_artifacts SET artifact_json=? "
                               "WHERE task_sd=? AND task_sid=? AND operation_id=? "
                               "AND stage=?", ('{"value": 9}', *identity[:3], "existing"))
            with self.assertRaisesRegex(RuntimeError, "corrupted"):
                store.save_or_load(*identity, "existing")

    def test_exact_started_marker_can_be_reused_without_changing_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            store = StageArtifactStore(Path(temp) / "stages.sqlite3")
            identity = ("source", "sid", "op", "input")
            store.begin_stage(*identity, "node_extraction", "exact-input")
            # A manually authorized resume reaches the same original marker.
            store.begin_stage(*identity, "node_extraction", "exact-input")
            with self.assertRaisesRegex(RuntimeError, "identity drift"):
                store.begin_stage(*identity, "node_extraction", "changed-input")


@unittest.skipUnless(HAS_GRAPHITI, "requires pinned Graphiti environment")
class CandidateSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_readback_proves_only_core_materialization(self):
        from graphiti_core.edges import EntityEdge
        from graphiti_core.nodes import EntityNode, EpisodicNode, EpisodeType

        now = datetime(2026, 9, 26, tzinfo=timezone.utc)
        episode = EpisodicNode(name="episode", group_id="kg_hub",
            source=EpisodeType.text, content="body",
            source_description="source", valid_at=now)
        node = EntityNode(name="Person", group_id="kg_hub")
        edge = EntityEdge(name="KNOWS", fact="fact", group_id="kg_hub",
            source_node_uuid=node.uuid, target_node_uuid=node.uuid,
            created_at=now)

        class Driver:
            def __init__(self):
                self.missing = None
                self.calls = []

            async def execute_query(self, query, **kwargs):
                self.calls.append(query)
                if "MATCH (e:Episodic {uuid: $uuid}) RETURN" in query:
                    return ([] if self.missing == "episode" else [{
                        "uuid": episode.uuid, "group_id": "kg_hub",
                        "name": "episode", "source_description": "source"}], None, None)
                if "MATCH (n:Entity)" in query:
                    return ([] if self.missing == "node" else [{
                        "uuid": node.uuid, "group_id": "kg_hub"}], None, None)
                if "RELATES_TO" in query:
                    return ([] if self.missing == "edge" else [{
                        "uuid": edge.uuid, "group_id": "kg_hub",
                        "source_uuid": node.uuid, "target_uuid": node.uuid}], None, None)
                return ([] if self.missing == "mention" else [{
                    "node_uuid": node.uuid, "group_id": "kg_hub"}], None, None)

        driver = Driver()
        async def inspect():
            return await inspect_graph_commit_materialization(
                driver, episode=episode, nodes=[node], entity_edges=[edge])
        self.assertEqual((await inspect())["phase"], "core_materialized")
        # Keep both label checks behind the projection. Moving them onto the
        # pattern turns this bounded lookup into a node scan on FalkorDB.
        query, = (q for q in driver.calls if "RELATES_TO" in q)
        self.assertIn("MATCH (a)-[r:RELATES_TO]->(b) WHERE r.uuid IN $uuids ", query)
        self.assertIn("WITH a, b, r, labels(a) AS src_labels, labels(b) AS dst_labels "
                      "WHERE 'Entity' IN src_labels AND 'Entity' IN dst_labels ", query)
        driver.missing = "edge"
        self.assertEqual((await inspect())["missing"]["entity_edges"], [edge.uuid])
        driver.missing = "episode"
        self.assertEqual((await inspect())["phase"], "core_absent")
        self.assertTrue(all("RETURN" in query for query in driver.calls))
        driver.missing = None
        # Graphiti may emit the same resolved node twice, or emit a relation
        # both as resolved and invalidated. The graph has one identity in each
        # case, so the readback must check that identity once.
        edge_expired = edge.model_copy(update={"expired_at": now})
        self.assertEqual((await inspect_graph_commit_materialization(
            driver, episode=episode, nodes=[node, node],
            entity_edges=[edge, edge_expired]))["phase"], "core_materialized")
        driver.missing = "edge"
        self.assertEqual((await inspect_graph_commit_materialization(
            driver, episode=episode, nodes=[node, node],
            entity_edges=[edge, edge_expired]))["missing"]["entity_edges"], [edge.uuid])
        driver.missing = None
        conflicting = edge.model_copy(update={"target_node_uuid": "other"})
        with self.assertRaisesRegex(RuntimeError, "conflicting expected graph identities"):
            await inspect_graph_commit_materialization(
                driver, episode=episode, nodes=[node],
                entity_edges=[edge, conflicting])
        with tempfile.TemporaryDirectory() as temp:
            store = StageArtifactStore(Path(temp) / "stages.sqlite3")
            store.begin_graph_commit("source", "sid", "op", "input", expected={
                "episode": episode.model_dump(mode="json"),
                "nodes": [node.model_dump(mode="json")],
                "entity_edges": [edge.model_dump(mode="json")],
                "saga_expected": True,
            })
            driver.missing = None
            proof = await inspect_started_graph_commit(
                driver, store, task_sd="source", task_sid="sid",
                operation_id="op", input_digest="input")
            self.assertEqual(proof["phase"], "core_materialized")
            self.assertTrue(proof["saga_expected"])
            self.assertFalse(proof["receipt_saved"])

    async def test_pinned_edge_attribute_and_commit_receipts_replay(self):
        from graphiti_core import Graphiti
        from graphiti_core.edges import EntityEdge, EpisodicEdge
        from graphiti_core.nodes import EntityNode, EpisodicNode, EpisodeType
        from graphiti_core.utils.maintenance import node_operations as ops

        with tempfile.TemporaryDirectory() as temp:
            store = StageArtifactStore(Path(temp) / "stages.sqlite3")
            graphiti = Graphiti.__new__(Graphiti)
            graphiti.clients = SimpleNamespace(llm_client=object())
            now = datetime(2026, 9, 26, tzinfo=timezone.utc)
            episode = EpisodicNode(
                name="episode", group_id="kg_hub", source=EpisodeType.text,
                content="body", source_description="source", valid_at=now)
            node = EntityNode(name="Person", group_id="kg_hub")
            edge = EntityEdge(name="KNOWS", fact="fact", group_id="kg_hub",
                              source_node_uuid=node.uuid, target_node_uuid=node.uuid,
                              created_at=now)
            episode_edge = EpisodicEdge(group_id="kg_hub",
                source_node_uuid=episode.uuid, target_node_uuid=node.uuid, created_at=now)
            calls = {"edge": 0, "attribute": 0, "commit": 0}

            async def edges(*_args):
                calls["edge"] += 1
                return [edge], [], [edge]

            async def attributes(*_args, **_kwargs):
                calls["attribute"] += 1
                return [node]

            async def commit(*_args):
                calls["commit"] += 1
                return [episode_edge], episode

            graphiti._extract_and_resolve_edges = edges
            graphiti._process_episode_data = commit
            identity = dict(store=store, task_sd="source", task_sid="sid",
                            operation_id="op", input_digest="input")
            with patch.object(ops, "extract_attributes_from_nodes", attributes):
                for replay in (False, True):
                    resolved, invalidated, new = await extract_and_resolve_edges_with_snapshot(
                        graphiti, episode, [node], [], {}, "kg_hub", None,
                        [node], {node.uuid: node.uuid}, None, **identity)
                    self.assertEqual(resolved[0].uuid, edge.uuid)
                    self.assertEqual(invalidated, [])
                    hydrated = await extract_attributes_with_snapshot(
                        graphiti, [node], episode, [], None, new, **identity)
                    timings = {}
                    receipt_edges, receipt_episode = await commit_episode_with_receipt(
                        graphiti, episode, hydrated, resolved, now, "kg_hub",
                        None, None, {node.uuid: [0]}, **identity, timings=timings)
                    self.assertEqual(set(timings), {"receipt_lookup"} if replay else
                                     {"receipt_lookup", "begin", "write", "receipt_save"})
                    self.assertTrue(all(v >= 0 for v in timings.values()))
                    self.assertEqual(receipt_edges[0].uuid, episode_edge.uuid)
                    self.assertEqual(receipt_episode.uuid, episode.uuid)
            self.assertEqual(calls, {"edge": 1, "attribute": 1, "commit": 1})

    async def test_interrupted_stage_and_uncertain_commit_freeze(self):
        from graphiti_core import Graphiti
        from graphiti_core.nodes import EntityNode, EpisodicNode, EpisodeType

        with tempfile.TemporaryDirectory() as temp:
            store = StageArtifactStore(Path(temp) / "stages.sqlite3")
            graphiti = Graphiti.__new__(Graphiti)
            now = datetime(2026, 9, 26, tzinfo=timezone.utc)
            episode = EpisodicNode(name="e", group_id="kg_hub",
                source=EpisodeType.text, content="body",
                source_description="source", valid_at=now)
            node = EntityNode(name="Person", group_id="kg_hub")
            calls = []

            async def failed_edges(*_args):
                calls.append("edge")
                raise TimeoutError("edge model result absent")

            async def uncertain_commit(*_args):
                calls.append("commit")
                raise TimeoutError("graph write outcome unknown")

            graphiti._extract_and_resolve_edges = failed_edges
            graphiti._process_episode_data = uncertain_commit
            identity = dict(store=store, task_sd="source", task_sid="sid",
                            operation_id="op", input_digest="input")
            async def edges():
                return await extract_and_resolve_edges_with_snapshot(
                    graphiti, episode, [node], [], {}, "kg_hub", None,
                    [node], {node.uuid: node.uuid}, None, **identity)
            with self.assertRaises(TimeoutError):
                await edges()
            with self.assertRaisesRegex(RuntimeError, "freeze"):
                await edges()
            async def commit():
                return await commit_episode_with_receipt(
                    graphiti, episode, [node], [], now, "kg_hub", None,
                    None, {node.uuid: [0]}, **identity)
            with self.assertRaises(TimeoutError):
                await commit()
            with self.assertRaisesRegex(RuntimeError, "freeze"):
                await commit()
            self.assertEqual(calls, ["edge", "commit"])

    async def test_real_extraction_restores_generated_node_uuid(self):
        from graphiti_core.nodes import EpisodicNode, EpisodeType
        from graphiti_core.prompts.extract_nodes import ExtractedEntity
        from graphiti_core.utils.maintenance import node_operations as ops

        with tempfile.TemporaryDirectory() as temp:
            store = StageArtifactStore(Path(temp) / "stages.sqlite3")
            episode = EpisodicNode(
                name="episode", group_id="kg_hub", source=EpisodeType.text,
                content="body", source_description="source",
                valid_at=datetime(2026, 9, 26, tzinfo=timezone.utc))
            calls = []

            async def model_answer(*_args):
                calls.append(1)
                return [ExtractedEntity(name="Person", entity_type_id=0)]

            async def run():
                return await extract_nodes_with_snapshot(
                    SimpleNamespace(llm_client=object()), episode, [], None,
                    None, None, store=store, task_sd="source", task_sid="sid",
                    operation_id="op", input_digest="input")

            with patch.object(ops, "_extract_nodes_single", model_answer):
                first_nodes, first_map = await run()
                second_nodes, second_map = await run()
            self.assertEqual(len(calls), 1)
            self.assertEqual(first_nodes[0].uuid, second_nodes[0].uuid)
            self.assertEqual(first_map, second_map)

    async def test_interrupted_resolution_reuses_candidates_and_node_uuids(self):
        from graphiti_core.nodes import EntityNode, EpisodicNode, EpisodeType
        from graphiti_core.utils.maintenance import node_operations as ops

        with tempfile.TemporaryDirectory() as temp:
            store = StageArtifactStore(Path(temp) / "stages.sqlite3")
            episode = EpisodicNode(
                name="episode", group_id="kg_hub", source=EpisodeType.text,
                content="body", source_description="source",
                valid_at=datetime(2026, 9, 26, tzinfo=timezone.utc))
            extracted = EntityNode(name="Person", group_id="kg_hub")
            candidate_a = EntityNode(name="Different A", group_id="kg_hub")
            candidate_b = EntityNode(name="Different B", group_id="kg_hub")
            clients = SimpleNamespace(llm_client=object())
            reads = []
            first = True
            from utils.model_attempt_journal import ModelAttemptJournal
            journal = ModelAttemptJournal(Path(temp) / "model-attempts.sqlite3")
            journal.prepare(key="failed-resolution", business_key="kg_hub.entity_extract",
                            source_description="source", source_obs_id="sid",
                            step_id="resolution-step", request_digest="resolution-input",
                            stage="node_resolution")
            journal.start_http("failed-resolution")
            journal.update_gateway_status(
                "failed-resolution", {"phase": "failed", "provider_call_started": True})
            journal.begin_task_execution("source", "sid", "initial")
            journal.finish_task_execution("source", "sid", "initial", state="failed")
            grant_id = journal.authorize_retry(
                "source", "sid", "resolution-step", "resolution-input",
                deadline_seconds=180, expected_stage="node_resolution")

            async def collect(*args):
                reads.append(1)
                return [[candidate_a if first else candidate_b]]

            async def resolve_llm(_client, nodes, indexes, state, *_args):
                if first:
                    raise TimeoutError("model result absent")
                selected = indexes.existing_nodes[0]
                state.resolved_nodes[0] = selected
                state.uuid_map[nodes[0].uuid] = selected.uuid

            async def run(nodes):
                return await resolve_nodes_with_candidate_snapshot(
                    clients, nodes, episode, [], None, store=store,
                    task_sd="source", task_sid="sid", operation_id="op",
                    input_digest="input")

            with patch.object(ops, "_collect_candidate_nodes", collect), \
                    patch.object(ops, "_resolve_with_llm", resolve_llm), \
                    patch.object(ops, "_resolve_with_similarity"):
                with self.assertRaises(TimeoutError):
                    await run([extracted])
                self.assertEqual(len(reads), 1)
                restored = load_extracted_nodes(
                    store, task_sd="source", task_sid="sid",
                    operation_id="op", input_digest="input")
                self.assertEqual(restored[0].uuid, extracted.uuid)
                first = False
                with patch.dict(os.environ, {
                        "KG_HUB_INGEST_BACKUP_PATH": str(Path(temp) / "ingest.jsonl")}):
                    from model_gateway_client import model_manual_resume
                    with model_manual_resume("source", "sid", "resolution-step",
                                             grant_id, "node_resolution"):
                        nodes, mapping, _ = await run(restored)
                self.assertEqual(nodes[0].uuid, candidate_a.uuid)
                self.assertEqual(mapping[extracted.uuid], candidate_a.uuid)
                self.assertEqual(len(reads), 1)
                replayed, _, _ = await run([extracted])
                self.assertEqual(replayed[0].uuid, candidate_a.uuid)
                self.assertEqual(len(reads), 1)
                with self.assertRaisesRegex(RuntimeError, "UUID/input drift"):
                    await run([EntityNode(name="Person", group_id="kg_hub")])

    async def test_stage_input_digest_is_immutable(self):
        with tempfile.TemporaryDirectory() as temp:
            store = StageArtifactStore(Path(temp) / "stages.sqlite3")
            self.assertEqual(store.save_or_load("sd", "sid", "op", "hash", "stage", [1]), [1])
            self.assertEqual(store.save_or_load("sd", "sid", "op", "hash", "stage"), [1])
            with self.assertRaisesRegex(RuntimeError, "input drift"):
                store.save_or_load("sd", "sid", "op", "changed", "stage")
            store.begin_graph_commit("sd", "sid", "op", "hash")
            with self.assertRaisesRegex(RuntimeError, "freeze"):
                store.begin_graph_commit("sd", "sid", "op", "hash")


if __name__ == "__main__":
    unittest.main()
