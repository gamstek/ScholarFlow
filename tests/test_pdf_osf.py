import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app.harvest.literature import pdf_resolver


_DOI = "10.31234/osf.io/test1_v2"
_PUBLIC_FILE_URL = "https://osf.io/download/test2/"


def osf_metadata(file_name: str, mirror: str | None = None) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/preprints/test1_v2/":
            return httpx.Response(200, json={"data": {
                "id": "test1_v2",
                "links": {"preprint_doi": f"https://doi.org/{_DOI}"},
                "attributes": {"public": True, "is_published": True, "date_withdrawn": None},
                "relationships": {"primary_file": {"data": {"id": "file-id-v2", "type": "files"}}},
            }})
        if request.url.path == "/v2/files/file-id-v2/":
            return httpx.Response(200, json={"data": {
                "id": "file-id-v2",
                "attributes": {"name": file_name},
                "links": {"download": _PUBLIC_FILE_URL},
            }})
        if request.url.host == "www.ebi.ac.uk":
            return httpx.Response(200, json={"resultList": {"result": []}})
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"doi": _DOI, "best_oa_location": {"pdf_url": mirror}})
        raise AssertionError(f"Unexpected lookup: {request.url}")

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


class OsfPdfTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_published_pdf_for_the_requested_version(self):
        client = osf_metadata("manuscript-v2.PDF")
        resolver = pdf_resolver.OpenAccessPdfResolver()
        resolver.paper_repo.update_file_paths = AsyncMock()
        paper = {"id": 15, "doi": _DOI, "title": "OSF fixture"}
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory) / "transfer.pdf"
            temp.write_bytes(b"%PDF-1.7\n" + b"body" * 300)
            final = Path(directory) / "saved.pdf"
            with (patch.object(pdf_resolver.httpx, "AsyncClient", return_value=client),
                  patch.object(pdf_resolver, "get_pdf_path", return_value=final),
                  patch.object(resolver, "_download_url_to_temp_file", return_value=temp) as download):
                result = await resolver.download_for_paper(paper)
            self.assertTrue(result.success)
            self.assertTrue(final.is_file())
            download.assert_called_once_with(_PUBLIC_FILE_URL)
            self.assertEqual(resolver.paper_repo.update_file_paths.await_args.kwargs["status"], "pdf_downloaded")

    async def test_public_osf_word_file_is_reported_as_needing_a_pdf(self):
        resolver = pdf_resolver.OpenAccessPdfResolver()
        clients = [osf_metadata("manuscript-v2.docx"), osf_metadata("manuscript-v2.docx")]
        with (patch.object(pdf_resolver.httpx, "AsyncClient", side_effect=clients),
              patch.object(pdf_resolver, "get_pdf_path"),
              patch.object(resolver, "_download_url_to_temp_file") as download):
            result = await resolver.download_for_paper({"id": 15, "doi": _DOI, "title": "OSF fixture"})
        self.assertEqual(result.status, "no_url")
        self.assertIn("DOCX（Word）", result.message)
        download.assert_not_called()

    async def test_exact_doi_archive_pdf_is_tried_after_osf_download_failure(self):
        mirror = "https://archive.example.org/manuscript.pdf"
        clients = [osf_metadata("manuscript-v2.pdf", mirror), osf_metadata("manuscript-v2.pdf", mirror)]
        resolver = pdf_resolver.OpenAccessPdfResolver()
        resolver.paper_repo.update_file_paths = AsyncMock()
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory) / "transfer.pdf"
            temp.write_bytes(b"%PDF-1.7\n" + b"body" * 300)
            with (patch.object(pdf_resolver.httpx, "AsyncClient", side_effect=clients),
                  patch.object(pdf_resolver, "get_pdf_path", return_value=Path(directory) / "saved.pdf"),
                  patch.object(resolver, "_download_url_to_temp_file", side_effect=[RuntimeError("OSF 超时"), temp])):
                result = await resolver.download_for_paper({"id": 15, "doi": _DOI, "title": "OSF fixture"})
            self.assertTrue(result.success)
            self.assertEqual(result.source_url, mirror)

    async def test_doi_landing_page_is_a_missing_pdf_with_an_actionable_message(self):
        @contextmanager
        def landing_page(*_):
            yield httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<!doctype html>Article page")

        with (patch.object(pdf_resolver, "open_public_pdf_response", side_effect=landing_page),
              patch.object(pdf_resolver, "get_pdf_path")):
            result = await pdf_resolver.OpenAccessPdfResolver().download_for_paper({
                "id": 16, "title": "Bibliography fixture", "pdf_url": "https://doi.org/10.9999/fixture",
            })
        self.assertEqual(result.status, "no_url")
        self.assertIn("只返回文献网页", result.message)
