import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import BackgroundTasks, FastAPI

from app.api.library_mutations import LibraryMutationMiddleware


class ClearLibraryTests(unittest.IsolatedAsyncioTestCase):
    async def test_clear_waits_for_background_writes_and_rejects_new_writes(self):
        started = asyncio.Event()
        release = asyncio.Event()
        order = []
        app = FastAPI()

        async def background():
            started.set()
            await release.wait()
            order.append("writer finished")

        @app.post("/papers/import")
        async def import_paper(tasks: BackgroundTasks):
            tasks.add_task(background)
            return {"queued": True}

        @app.post("/admin/clear-all")
        async def clear():
            order.append("clear")
            return {"cleared": True}

        gated = LibraryMutationMiddleware(app)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gated), base_url="http://testserver") as client:
            writer = asyncio.create_task(client.post("/papers/import"))
            await asyncio.wait_for(started.wait(), 2)
            clearing = asyncio.create_task(client.post("/admin/clear-all"))
            await asyncio.sleep(0)
            try:
                response = await asyncio.wait_for(client.post("/papers/import"), 2)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(order, [])
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(writer, clearing), 2)
            self.assertEqual(order, ["writer finished", "clear"])


class VectorRetrievalTests(unittest.IsolatedAsyncioTestCase):
    async def test_retired_vectors_cannot_hide_current_evidence(self):
        from types import SimpleNamespace

        import numpy as np

        from app.rag import retriever
        from app.rag.vector_store import FaissVectorStore

        store = FaissVectorStore(dimension=2)
        store.create_empty_index()
        # A live chunk with a superseded vector ID must also be ignored.
        store.add_embeddings(np.array([[1, 0]] * 8 + [[0.5, 0.5]], dtype=np.float32),
                             [{"chunk_id": i} for i in range(1, 9)] + [{"chunk_id": 1}])
        engine = object.__new__(retriever.LocalChunkRetriever)
        engine.vector_store = store
        engine._search_lock = threading.Lock()
        engine.embedder = SimpleNamespace(encode_query=lambda _query: np.array([1, 0], dtype=np.float32))
        live = {"chunk_id": 1, "faiss_vector_id": 8, "paper_id": 50, "paper_title": "Current revision", "text": "New text"}

        async def lookup(ids):
            return {1: live} if 1 in ids else {}

        with patch.object(retriever, "get_chunks_with_papers", new=AsyncMock(side_effect=lookup)):
            evidence = await engine.retrieve("Find the current revision", top_k=1)
        self.assertEqual([(item.chunk_id, item.score, item.text) for item in evidence], [(1, 0.5, "New text")])


class AgentContextTests(unittest.TestCase):
    def test_full_tool_results_are_restored_and_old_calls_are_not_requeued(self):
        from langchain_core.messages import AIMessage, ToolMessage
        from app.agent import agent

        session = agent.SessionManager

        class AgentFixture:
            input = None

            def invoke(self, payload):
                self.input = payload["messages"]
                if self.input[-1].content.endswith("下一页"):
                    return {"messages": [*self.input, AIMessage(content="下一页就绪")]}
                search = {"name": "search_papers", "args": {"query": "archives"}, "id": "search-1"}
                library = {"name": "list_library", "args": {"offset": 20}, "id": "list-1"}
                save = {"name": "import_paper", "args": {"title": "Example"}, "id": "save-1"}
                return {"messages": [*self.input, AIMessage(content="", tool_calls=[search, library, save]),
                    ToolMessage(content=json.dumps({"results": [{"title": "Example", "pmcid": "PMC123", "pdf_url": "https://example.org/doc.pdf"}]}), tool_call_id="search-1"),
                    ToolMessage(content=json.dumps({"offset": 20, "next_offset": 40}), tool_call_id="list-1"),
                    ToolMessage(content=json.dumps({"paper_id": 52, "status": "metadata_only"}), tool_call_id="save-1"),
                    AIMessage(content="已找到文献。"),
                ]}

        fixture = AgentFixture()
        with tempfile.TemporaryDirectory() as directory:
            with (patch.object(agent, "_SESSIONS_FILE", Path(directory) / "sessions.json"),
                  patch.object(agent, "get_agent", return_value=fixture),
                  patch.object(session, "_sessions", {}), patch.object(session, "_loaded", False),
                  patch.object(session, "_turn_locks", {})):
                first = agent.run_agent("查找文献")
                self.assertEqual(first["imported_paper_ids"], [52])
                session._sessions.clear()
                session._loaded = False
                second = agent.run_agent("下一页", session_id=first["session_id"])
                self.assertFalse(second["imported_paper_ids"])
                results = {msg.tool_call_id: json.loads(msg.content) for msg in fixture.input if isinstance(msg, ToolMessage)}
                self.assertEqual(results["list-1"]["next_offset"], 40)
                self.assertEqual(results["search-1"]["results"][0]["pdf_url"], "https://example.org/doc.pdf")
