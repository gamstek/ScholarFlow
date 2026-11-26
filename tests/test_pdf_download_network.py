import socket
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app.harvest.literature import _public_pdf_http as pdf_http


def dns_record(address: str, port: int = 443) -> tuple:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return (family, socket.SOCK_STREAM, 6, "", (address, port))


class PublicPdfHttpTests(unittest.TestCase):
    def test_fake_dns_uses_real_addresses_for_download_and_redirect(self):
        public = {"articles.example.org": "104.18.33.244", "assets.example.org": "172.64.154.12"}
        requests = []

        def lookup(url, *, params, **_):
            return httpx.Response(200, request=httpx.Request("GET", url), json={
                "Status": 0, "Answer": [{"type": 1, "data": public[params["name"]]}],
            })

        def handle(request):
            host = request.headers["host"]
            requests.append((host, request.url.host, request.url.path, request.extensions.get("sni_hostname")))
            if request.url.path == "/article":
                return httpx.Response(302, headers={"Location": "https://assets.example.org/copies/paper.pdf"})
            if request.url.path == "/copies/paper.pdf":
                return httpx.Response(302, headers={"Location": "latest.pdf"})
            return httpx.Response(200, content=b"%PDF-1.7 fixture")

        with (patch.object(pdf_http.socket, "getaddrinfo", return_value=[dns_record("198.18.0.47"), dns_record("2001:2::67")]),
              patch.object(pdf_http.httpx, "get", side_effect=lookup),
              httpx.Client(transport=httpx.MockTransport(handle)) as client,
              pdf_http.open_public_pdf_response(client, "https://articles.example.org/article", {}) as response):
            self.assertEqual(response.read(), b"%PDF-1.7 fixture")
        self.assertEqual(requests, [
            ("articles.example.org", public["articles.example.org"], "/article", "articles.example.org"),
            ("assets.example.org", public["assets.example.org"], "/copies/paper.pdf", "assets.example.org"),
            ("assets.example.org", public["assets.example.org"], "/copies/latest.pdf", "assets.example.org"),
        ])

    def test_private_dns_answer_is_refused_after_a_public_redirect(self):
        def lookup(host, port, **_):
            if host == "articles.example.org":
                return [dns_record("104.18.33.244", port)]
            return [dns_record("192.168.0.20", port), dns_record("198.18.0.47", port)]

        requests = []

        def handle(request):
            requests.append(request.headers["host"])
            return httpx.Response(302, headers={"Location": "https://private.example.org/paper.pdf"})

        with (patch.object(pdf_http.socket, "getaddrinfo", side_effect=lookup),
              patch.object(pdf_http.httpx, "get") as fallback,
              httpx.Client(transport=httpx.MockTransport(handle)) as client,
              self.assertRaisesRegex(ValueError, "未指向公开站点")):
            with pdf_http.open_public_pdf_response(client, "https://articles.example.org/article", {}):
                self.fail("The private redirect was contacted")
        self.assertEqual(requests, ["articles.example.org"])
        fallback.assert_not_called()

    def test_synthetic_address_requires_a_public_dns_result(self):
        response = httpx.Response(200, request=httpx.Request("GET", "https://1.1.1.1/dns-query"), json={
            "Status": 0, "Answer": [{"type": 1, "data": "192.168.0.20"}],
        })
        with (patch.object(pdf_http.socket, "getaddrinfo", return_value=[dns_record("198.18.0.47")]),
              patch.object(pdf_http.httpx, "get", return_value=response),
              self.assertRaisesRegex(ValueError, "真实 DNS 结果未指向公开站点")):
            pdf_http._public_addresses("articles.example.org", 443)

    def test_download_redirect_does_not_forward_openalex_credentials_to_storage_host(self):
        seen = []

        def handle(request):
            seen.append((request.headers["host"], request.headers.get("authorization")))
            if len(seen) == 1:
                return httpx.Response(302, headers={"Location": "https://storage.example.org/paper.pdf"})
            return httpx.Response(200, content=b"%PDF-1.7 fixture")

        url = "https://content.openalex.org/works/W123456.pdf"
        with (patch.object(pdf_http.socket, "getaddrinfo", return_value=[dns_record("104.18.33.244")]),
              httpx.Client(transport=httpx.MockTransport(handle)) as client,
              pdf_http.open_public_pdf_response(client, url, {"Authorization": "Bearer fixture"}) as response):
            self.assertTrue(response.read().startswith(b"%PDF-"))
        self.assertEqual(seen, [("content.openalex.org", "Bearer fixture"), ("storage.example.org", None)])


class PdfDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_europe_pmc_read_timeout_leaves_openalex_pdf_candidate(self):
        from app.harvest.literature.pdf_resolver import OpenAccessPdfResolver

        def handle(request):
            if request.url.host == "www.ebi.ac.uk":
                raise httpx.ReadTimeout("Timed out", request=request)
            return httpx.Response(200, json={
                "best_oa_location": {"pdf_url": "https://articles.example.org/paper.pdf"},
            })

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch("app.harvest.literature.pdf_resolver.httpx.AsyncClient", return_value=client):
            urls, errors, cached_pdf = await OpenAccessPdfResolver()._discover_pdf_urls({"doi": "10.9999/fixture"})
        self.assertEqual(urls, ["https://articles.example.org/paper.pdf"])
        self.assertEqual(errors, ["Europe PMC 开放全文查询失败（等待站点响应超时）"])
        self.assertIsNone(cached_pdf)

    async def test_publisher_block_and_archive_timeout_still_save_the_openalex_pdf(self):
        from types import SimpleNamespace

        from app.harvest.literature import pdf_resolver

        publisher = "https://publisher.example.org/article.pdf"
        cache = "https://content.openalex.org/works/W123456.pdf"
        pdf = b"%PDF-1.7\n" + b"archive fixture " * 100

        def metadata(request):
            if request.url.host == "www.ebi.ac.uk":
                return httpx.Response(200, json={"resultList": {"result": []}})
            if request.url.host == "pmc-oa-opendata.s3.amazonaws.com":
                raise httpx.ReadTimeout("Archive lookup timed out", request=request)
            return httpx.Response(200, json={
                "id": "https://openalex.org/W123456", "doi": "https://doi.org/10.9999/fixture",
                "ids": {"pmcid": "https://pmc.ncbi.nlm.nih.gov/articles/PMC12345"},
                "best_oa_location": {"pdf_url": publisher}, "content_urls": {"pdf": cache},
            })

        @contextmanager
        def response(_, url, headers):
            if url == publisher:
                self.assertNotIn("Authorization", headers)
                request = httpx.Request("GET", url)
                httpx.Response(403, request=request).raise_for_status()
            self.assertEqual(url, cache)
            self.assertEqual(headers.get("Authorization"), "Bearer fixture")
            yield httpx.Response(200, content=pdf)

        client = httpx.AsyncClient(transport=httpx.MockTransport(metadata))
        resolver = pdf_resolver.OpenAccessPdfResolver()
        resolver.paper_repo.update_file_paths = AsyncMock()
        with tempfile.TemporaryDirectory() as directory:
            saved = Path(directory) / "paper.pdf"
            with (patch.object(pdf_resolver.httpx, "AsyncClient", return_value=client),
                  patch.object(pdf_resolver, "get_config", return_value=SimpleNamespace(openalex_api_key="fixture")),
                  patch.object(pdf_resolver, "open_public_pdf_response", side_effect=response),
                  patch.object(pdf_resolver, "get_pdf_path", return_value=saved)):
                outcome = await resolver.download_for_paper({"id": 90, "title": "Fixture", "doi": "10.9999/fixture"})
            self.assertTrue(outcome.success, outcome.message)
            self.assertEqual(outcome.source_url, cache)
            self.assertEqual(saved.read_bytes(), pdf)
        self.assertEqual(resolver.paper_repo.update_file_paths.await_args.kwargs["status"], "pdf_downloaded")
