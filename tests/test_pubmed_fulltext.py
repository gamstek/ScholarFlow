import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app.harvest.literature import pdf_resolver
from app.harvest.literature.pubmed_client import PubmedClient


PMCID = "PMC12345"
VERSION = f"{PMCID}.2"
VERSION_PDF = f"https://pmc-oa-opendata.s3.amazonaws.com/{VERSION}/{VERSION}.pdf"
PMID = "67890"


class PubmedMetadataTests(unittest.TestCase):
    def test_summary_keeps_the_reported_pmcid_and_doi(self):
        client = PubmedClient()
        data = {"result": {"uids": [PMID], PMID: {
            "uid": PMID, "title": "Archive fixture",
            "articleids": [{"idtype": "doi", "value": "10.9999/fixture"},
                           {"idtype": "pmc", "value": PMCID}],
        }}}
        with patch.object(client, "_request_json", return_value=data):
            paper, = client._esummary([PMID])
        self.assertEqual((paper.pmid, paper.pmcid, paper.doi), (PMID, PMCID, "10.9999/fixture"))


class PubmedFulltextTests(unittest.IsolatedAsyncioTestCase):
    async def test_pmid_retry_saves_pmcid_and_downloads_the_matching_archive_pdf(self):
        def handle(request):
            if request.url.path.endswith("/elink.fcgi"):
                return httpx.Response(200, json={"linksets": [{"ids": [PMID], "linksetdbs": [
                    {"linkname": "pubmed_pmc", "links": ["12345"]},
                ]}]})
            if request.url.host == "pmc-oa-opendata.s3.amazonaws.com" and request.url.path == "/":
                return httpx.Response(200, content=f"""<ListBucketResult xmlns="urn:s3">
                    <IsTruncated>false</IsTruncated><Contents><Key>metadata/{PMCID}.1.json</Key></Contents>
                    <Contents><Key>metadata/{VERSION}.json</Key></Contents></ListBucketResult>""")
            if request.url.path.endswith(f"{VERSION}.json"):
                return httpx.Response(200, json={"pmcid": PMCID, "pmid": int(PMID), "is_manuscript": False,
                    "pdf_url": f"s3://pmc-oa-opendata/{VERSION}/{VERSION}.pdf?md5=published"})
            if request.url.path.endswith(f"{PMCID}.1.json"):
                return httpx.Response(200, json={"pmcid": PMCID, "pmid": "10001", "is_manuscript": False,
                    "pdf_url": f"s3://pmc-oa-opendata/{PMCID}.1/{PMCID}.1.pdf"})
            raise AssertionError(request.url)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        resolver = pdf_resolver.OpenAccessPdfResolver()
        resolver.paper_repo.fill_missing_pmcid = AsyncMock(return_value=True)
        resolver.paper_repo.update_file_paths = AsyncMock()
        with tempfile.TemporaryDirectory() as directory:
            incoming = Path(directory) / "download.pdf"
            incoming.write_bytes(b"%PDF-1.7\n" + b"fixture" * 300)
            dest = Path(directory) / "saved.pdf"
            with (patch.object(pdf_resolver.httpx, "AsyncClient", return_value=client),
                  patch.object(pdf_resolver, "get_pdf_path", return_value=dest),
                  patch.object(resolver, "_download_url_to_temp_file", return_value=incoming) as download):
                result = await resolver.download_for_paper({"id": 40, "title": "Fixture", "pmid": PMID})
            self.assertTrue(result.success, result.message)
            self.assertTrue(dest.is_file())
        resolver.paper_repo.fill_missing_pmcid.assert_awaited_once_with(40, PMCID)
        download.assert_called_once_with(VERSION_PDF)

    async def test_only_pmid_gets_a_clear_no_pdf_result_even_if_europe_pmc_times_out(self):
        def handle(request):
            if request.url.path.endswith("/elink.fcgi"):
                return httpx.Response(200, json={"linksets": [{"ids": [PMID]}]})
            if request.url.host == "www.ebi.ac.uk":
                raise httpx.ReadTimeout("fixture", request=request)
            if request.url.host == "api.openalex.org":
                self.assertEqual(request.url.path, f"/works/pmid:{PMID}")
                return httpx.Response(200, json={"ids": {"pmid": f"https://pubmed.ncbi.nlm.nih.gov/{PMID}"},
                                             "open_access": {"is_oa": False}})
            raise AssertionError(request.url)

        make_client = httpx.AsyncClient
        with tempfile.TemporaryDirectory() as directory:
            with (patch.object(pdf_resolver.httpx, "AsyncClient", side_effect=lambda **_: make_client(transport=httpx.MockTransport(handle))),
                  patch.object(pdf_resolver, "get_pdf_path", return_value=Path(directory) / "unused.pdf")):
                result = await pdf_resolver.OpenAccessPdfResolver().download_for_paper({"id": 41, "title": "Fixture", "pmid": PMID})
        self.assertEqual(result.status, "no_url")
        self.assertIn("NCBI 未找到对应的 PMC 全文档案", result.message)
