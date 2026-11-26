"""Literature regression checks. Integration tests require an isolated PostgreSQL database."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote


class MetadataTests(unittest.TestCase):
    def test_journal_and_open_pdf_survive_cross_source_deduplication(self):
        from app.harvest.harvester import LiteratureHarvester
        from app.harvest.literature.europe_pmc_client import EuropePmcClient, PaperMetadata
        from app.harvest.literature.openalex_client import openalex_pdf_urls

        sparse = PaperMetadata(title="Storage study", doi="10.9999/fixture", source="pubmed")
        article = EuropePmcClient()._parse_result_item({
            "title": "Storage study",
            "doi": "10.9999/fixture",
            "pmcid": "PMC12345",
            "journalInfo": {"journal": {"title": "Journal of Storage"}},
        })
        self.assertIsNotNone(article)
        combined = LiteratureHarvester._deduplicate(None, [sparse, article])
        self.assertEqual(len(combined), 1)
        self.assertEqual((combined[0].journal, combined[0].pmcid), ("Journal of Storage", "PMC12345"))
        self.assertEqual(openalex_pdf_urls({
            "open_access": {"is_oa": True, "oa_url": "https://example.org/article"},
            "best_oa_location": {"pdf_url": "https://example.org/article.pdf"},
        })[0], "https://example.org/article.pdf")

    def test_same_title_does_not_merge_distinct_identifiers_or_pdf_links(self):
        from app.harvest.harvester import LiteratureHarvester
        from app.harvest.literature.europe_pmc_client import PaperMetadata

        first = PaperMetadata(title="Editorial", pmid="123")
        second = PaperMetadata(title="Editorial", doi="10.9999/second", pmid="124", pdf_url="https://example.org/other.pdf")
        refreshed = PaperMetadata(title="Updated title", pmid="https://pubmed.ncbi.nlm.nih.gov/123/", journal="First journal")
        results = LiteratureHarvester._deduplicate(None, [first, second, refreshed])
        self.assertEqual(len(results), 2)
        self.assertEqual((first.journal, first.doi, first.pdf_url), ("First journal", None, None))


@unittest.skipUnless(os.getenv("SCHOLARFLOW_TEST_DATABASE_URL"), "requires isolated PostgreSQL")
class LiteratureWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import httpx
        from app import main
        from app.storage.database import DATABASE_URL, init_db
        from app.storage.repositories import PaperRepository

        self.assertEqual(DATABASE_URL, os.environ["SCHOLARFLOW_TEST_DATABASE_URL"])
        await init_db()
        self.repo = PaperRepository()
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://testserver")
        self.addAsyncCleanup(self.http.aclose)

    @staticmethod
    def pdf(title: str, *, with_text: bool = True, sentence: str = "A controlled storage study compares the long-term stability of archival paper. ") -> bytes:
        import fitz

        with fitz.open() as document:
            page = document.new_page()
            document.set_metadata({"title": title})
            if with_text:
                page.insert_textbox(fitz.Rect(55, 55, 540, 750), sentence * 14)
            return document.tobytes()

    async def test_existing_pdf_index_preview_download_and_retrieval(self):
        from app import main
        from app.rag.embedder import DEFAULT_EMBEDDING_MODEL
        from app.services import pipeline_service
        from app.storage.database import PAPERS_DIR

        paper_id = await self.repo.upsert_paper(title="归档研究", journal="档案期刊", year=2026, source="manual_import")
        pdf_path = PAPERS_DIR / f"regression-{paper_id}.pdf"
        original = self.pdf("An embedded title different from the citation")
        pdf_path.write_bytes(original)
        await self.repo.update_file_paths(paper_id, local_pdf_path=str(pdf_path), status="pdf_downloaded")
        query = {"query": "archive paper storage stability", "top_k": 5}
        # Open the retriever before processing to cover its cached index refresh.
        retriever = main.get_cached_retriever(DEFAULT_EMBEDDING_MODEL, None)

        start = await self.http.get(f"/papers/{paper_id}/pdf", headers={"Range": "bytes=0-7"})
        self.assertEqual(start.status_code, 206, start.text)
        self.assertEqual(start.content, original[:8])
        self.assertTrue(start.headers["content-disposition"].startswith("inline;"))
        download = await self.http.get(f"/papers/{paper_id}/pdf?download=true")
        self.assertEqual(download.content, original)
        self.assertTrue(download.headers["content-disposition"].startswith("attachment;"))
        self.assertIn("2026-档案期刊-归档研究.pdf", unquote(download.headers["content-disposition"]))

        with patch.object(pipeline_service, "_index_embedder", return_value=retriever.embedder):
            processed = await self.http.post(f"/papers/{paper_id}/process")
        self.assertEqual(processed.status_code, 200, processed.text)
        paper = (await self.http.get(f"/papers/{paper_id}")).json()
        self.assertEqual((paper["status"], paper["pipeline_step"], paper["pipeline_error"]),
                         ("indexed", "done", None), paper)
        self.assertEqual(paper["title"], "归档研究")
        self.assertTrue(paper["has_pdf"])
        self.assertFalse(paper["is_processing"])
        search = await self.http.post("/chunks/search", json=query)
        self.assertEqual(search.status_code, 200, search.text)
        self.assertIn(paper_id, {source["paper_id"] for source in search.json()["sources"]})
        stats = (await self.http.get("/stats")).json()
        self.assertGreater(next(row["count"] for row in stats["paper_status"] if row["status"] == "indexed"), 0)
        self.assertEqual(stats["processing_count"], 0)

    async def test_agent_import_uses_pmcid_without_a_direct_url(self):
        from langchain_core.messages import AIMessage, ToolMessage
        from app.agent import agent, tools
        from app.harvest.literature import pdf_resolver

        original = self.pdf("Agent-imported fixture with public full text")
        archive_url = "https://pmc-oa-opendata.s3.amazonaws.com/PMC12345678.1/PMC12345678.1.pdf"

        def download(_, url):
            self.assertEqual(url, archive_url)
            with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as file:
                file.write(original)
                return Path(file.name)

        class AgentFixture:
            def invoke(self, _):
                args = {"title": "Agent storage fixture", "pmcid": "PMC12345678", "journal": "Storage Letters"}
                call = {"name": "import_paper", "args": args, "id": "import-fixture"}
                return {"messages": [
                    AIMessage(content="", tool_calls=[call]),
                    ToolMessage(content=tools.import_paper.invoke(args), tool_call_id="import-fixture"),
                    AIMessage(content="已入库，正在处理全文。"),
                ]}

        with (patch.object(pdf_resolver.OpenAccessPdfResolver, "_download_url_to_temp_file", download),
              patch.object(pdf_resolver, "archive_pdf_urls", return_value=[archive_url]),
              patch.object(agent, "get_agent", return_value=AgentFixture())):
            response = await self.http.post("/agent/chat", json={"message": "入库这篇测试论文"})
        self.assertEqual(response.status_code, 200, response.text)
        paper_id = json.loads(response.json()["tool_calls"][0]["output"])["paper_id"]
        paper = await self.repo.get_paper(paper_id)
        self.assertEqual((paper["status"], paper["pmcid"], paper["journal"], paper["pdf_url"]),
                         ("indexed", "PMC12345678", "Storage Letters", None), paper)

    async def test_no_public_pdf_and_parser_error_are_recoverable(self):
        imported = await self.http.post("/papers/import", json={"title": "A record without a public PDF"})
        self.assertEqual(imported.status_code, 200, imported.text)
        paper_id = imported.json()["paper_id"]
        paper = await self.repo.get_paper(paper_id)
        self.assertEqual((paper["status"], paper["pipeline_step"]), ("metadata_only", "needs_pdf"))
        self.assertIn("上传", paper["pipeline_error"])

        url = f"/papers/{paper_id}/upload-pdf"
        with self.assertLogs("scholarflow.pipeline", level="ERROR"):
            blank = await self.http.post(url, files={"file": ("blank.pdf", self.pdf("Blank", with_text=False))})
        self.assertEqual(blank.status_code, 200, blank.text)
        failed = await self.repo.get_paper(paper_id)
        self.assertEqual((failed["status"], failed["pipeline_step"]), ("pdf_downloaded", "failed"))
        self.assertIn("解析 PDF", failed["pipeline_error"])

        repaired = await self.http.post(url, files={"file": ("replacement.pdf", self.pdf("Recovery"))})
        self.assertEqual(repaired.status_code, 200, repaired.text)
        recovered = await self.repo.get_paper(paper_id)
        self.assertEqual((recovered["status"], recovered["pipeline_error"]), ("indexed", None), recovered)

    async def test_library_and_agent_pagination_expose_records_after_fifty(self):
        import asyncio
        from app.agent.tools import list_library
        from app.storage.database import async_session_factory
        from app.storage.models import Paper

        async with async_session_factory() as session:
            session.add_all(Paper(title=f"Pagination fixture {i}", year=2025, source="test", status="metadata_only")
                            for i in range(54))
            await session.commit()
        first = (await self.http.get("/papers?limit=50&offset=0")).json()
        second = (await self.http.get("/papers?limit=50&offset=50")).json()
        self.assertEqual(first["total"], second["total"])
        self.assertEqual(len(first["papers"]), 50)
        self.assertEqual(len(second["papers"]), first["total"] - 50)
        self.assertTrue({p["id"] for p in first["papers"]}.isdisjoint(p["id"] for p in second["papers"]))
        tool_page = json.loads(await asyncio.to_thread(list_library.invoke, {"limit": 50, "offset": 50}))
        self.assertEqual(tool_page["total"], second["total"])
        self.assertEqual([p["id"] for p in tool_page["papers"]], [p["id"] for p in second["papers"]])

    async def test_distinct_dois_can_be_imported_with_identical_title_and_year(self):
        first = await self.repo.upsert_paper(title="An editorial", year=2026, doi="10.9999/a", pmid="777")
        second = await self.repo.upsert_paper(title="An editorial", year=2026, doi="10.9999/b")
        self.assertNotEqual(first, second)
        with self.assertRaisesRegex(ValueError, "文献标识.*冲突"):
            await self.repo.upsert_paper(title="An editorial", doi="10.9999/b", pmid="777")
        self.assertEqual((await self.repo.get_paper(first))["doi"], "10.9999/a")

    async def test_replacement_failure_keeps_old_pdf_and_chunks_then_publishes_new_pair(self):
        from app.storage.repositories import ChunkRepository

        old = self.pdf("Original")
        response = await self.http.post("/papers/upload-pdf", files={"file": ("old.pdf", old)})
        self.assertEqual(response.status_code, 200, response.text)
        paper_id = response.json()["paper_id"]
        self.assertEqual((await self.repo.get_paper(paper_id))["status"], "indexed")
        chunks = ChunkRepository()
        before = await chunks.list_chunks_by_paper(paper_id)
        path = f"/papers/{paper_id}"
        with self.assertLogs("scholarflow.pipeline", level="ERROR"):
            failed = await self.http.post(f"{path}/upload-pdf", files={"file": ("blank.pdf", self.pdf("Blank", with_text=False))})
        self.assertEqual(failed.status_code, 200, failed.text)
        self.assertEqual((await self.http.get(f"{path}/pdf")).content, old)
        self.assertEqual(await chunks.list_chunks_by_paper(paper_id), before)
        self.assertEqual((await self.repo.get_paper(paper_id))["pipeline_step"], "failed")

        new = self.pdf("Replacement", sentence="The revised manuscript measures folding endurance in preservation boxes. ")
        updated = await self.http.post(f"{path}/upload-pdf", files={"file": ("new.pdf", new)})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual((await self.repo.get_paper(paper_id))["status"], "indexed")
        self.assertEqual((await self.http.get(f"{path}/pdf")).content, new)
        self.assertIn("folding endurance", (await self.http.get(f"{path}/text")).json()["full_text"])
        self.assertTrue({c["id"] for c in before}.isdisjoint({c["id"] for c in await chunks.list_chunks_by_paper(paper_id)}))

    async def test_batch_overwrite_uses_the_same_atomic_pdf_publication(self):
        from app.harvest.literature.pdf_resolver import OpenAccessPdfResolver

        source = "https://example.org/batch-replacement.pdf"
        paper_id = await self.repo.upsert_paper(title="Batch replacement fixture", pdf_url=source, is_open_access=1)
        path = f"/papers/{paper_id}"
        old = self.pdf("Original")
        upload = await self.http.post(f"{path}/upload-pdf", files={"file": ("original.pdf", old)})
        self.assertEqual(upload.status_code, 200, upload.text)
        original = await self.repo.get_paper(paper_id)
        old_text = (await self.http.get(f"{path}/text")).json()["full_text"]
        self.assertEqual(original["status"], "indexed")

        new = self.pdf("Replacement", sentence="This archive revision tracks abrasion of conservation folders. ")
        fixture_downloads = iter([self.pdf("Blank", with_text=False), new])

        def download(_resolver, url):
            self.assertEqual(url, source)
            with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as file:
                file.write(next(fixture_downloads))
                return Path(file.name)

        settings = {"limit": 1, "overwrite": True, "include_already_downloaded": True}
        with (patch.object(OpenAccessPdfResolver, "list_candidate_papers", return_value=[original]),
              patch.object(OpenAccessPdfResolver, "_download_url_to_temp_file", download)):
            bad = (await self.http.post("/pipeline/download-pdfs", json=settings)).raise_for_status().json()
            self.assertEqual(bad["failed_count"], 1)
            self.assertEqual((await self.http.get(f"{path}/pdf")).content, old)
            self.assertEqual((await self.http.get(f"{path}/text")).json()["full_text"], old_text)
            self.assertEqual((await self.repo.get_paper(paper_id))["status"], "indexed")

            good = (await self.http.post("/pipeline/download-pdfs", json=settings)).raise_for_status().json()
            self.assertEqual(good["results"][0]["status"], "replaced", good)
        self.assertEqual((await self.http.get(f"{path}/pdf")).content, new)
        self.assertIn("abrasion of conservation", (await self.http.get(f"{path}/text")).json()["full_text"])
        self.assertEqual((await self.repo.get_paper(paper_id))["status"], "indexed")

    async def test_z_retry_rebuilds_vectors_when_a_faiss_file_is_missing(self):
        from app.storage.database import INDEX_DIR

        response = await self.http.post("/papers/upload-pdf", files={"file": ("missing-index.pdf", self.pdf("Indexed"))})
        self.assertEqual(response.status_code, 200, response.text)
        paper_id = response.json()["paper_id"]
        self.assertEqual((await self.repo.get_paper(paper_id))["status"], "indexed")
        (INDEX_DIR / "faiss.index").unlink()
        stats = await self.http.get("/stats")
        self.assertEqual(stats.status_code, 200, stats.text)
        self.assertEqual((await self.repo.get_paper(paper_id))["status"], "chunked")
        retry = await self.http.post(f"/papers/{paper_id}/process")
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual((await self.repo.get_paper(paper_id))["status"], "indexed")
        evidence = await self.http.post("/chunks/search", json={"query": "archive paper storage stability"})
        self.assertIn(paper_id, {source["paper_id"] for source in evidence.json()["sources"]})
