"""
pdf_resolver.py

开放获取 PDF 下载模块 PDF Resolver / Downloader。

作用：
1. 从数据库中筛选开放获取文献；
2. 根据 pdf_url 或 pmcid 构造候选 PDF URL；
3. 尝试下载 PDF；
4. 校验下载结果是否真的是 PDF；
5. 将本地路径写回 papers.local_pdf_path；
6. 将文献状态更新为 pdf_downloaded。

重要原则：
    只下载开放获取文献。
    不做 Sci-Hub、盗版源、绕过访问限制等操作。
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import text as sa_text

from app.config import get_config
from app.harvest.literature._osf_preprint import OsfPrimaryFile, osf_preprint_id, osf_primary_file
from app.harvest.literature._pmc_archive import archive_pdf_urls, linked_pmcid, normalize_pmcid
from app.harvest.literature._public_pdf_http import describe_http_failure, open_public_pdf_response
from app.harvest.literature.europe_pmc_client import extract_pdf_url
from app.harvest.literature.openalex_client import is_openalex_content_pdf, openalex_cached_pdf_url, openalex_pdf_urls
from app.services.paper_jobs import active_pipelines
from app.storage.database import async_session_factory, init_db
from app.storage.file_store import (
    calculate_sha256,
    existing_file,
    get_pdf_path,
    get_relative_path,
    is_probably_pdf,
)
from app.storage.repositories import PaperRepository, matching_paper_identifiers, paper_identifiers


class PdfLandingPage(ValueError):
    """提供的链接返回文献网页，没有返回 PDF。"""


class PdfAccessDenied(RuntimeError):
    """来源拒绝自动下载，用户可上传已取得的文件。"""


@dataclass
class PdfDownloadResult:
    """
    PDF 下载结果。

    字段说明：
        paper_id:
            文献 ID。

        success:
            是否下载成功。

        status:
            状态字符串。
            success / replaced / skipped / failed / not_pdf / no_url

        message:
            说明信息。

        source_url:
            实际尝试成功的 PDF URL。

        local_pdf_path:
            本地 PDF 相对路径。

        file_size_bytes:
            文件大小。

        sha256:
            文件哈希。
    """

    paper_id: int
    success: bool
    status: str
    message: str
    source_url: Optional[str] = None
    local_pdf_path: Optional[str] = None
    file_size_bytes: Optional[int] = None
    sha256: Optional[str] = None


class OpenAccessPdfResolver:
    """
    开放获取 PDF 解析与下载器。

    当前支持：
    1. 使用数据库中的 pdf_url；
    2. 通过 NCBI 关联 PMID 与 PMCID，从官方开放数据集获取 PDF；
    3. 从开放全文元数据找其他公开来源。

    注意：
        不是所有开放获取记录都一定能直接下载 PDF。
        有些链接是 HTML 页面，有些需要跳转，有些出版社不提供直接 PDF。
    """

    def __init__(
        self,
        timeout: int = 60,
        max_retries: int = 2,
        retry_sleep: float = 1.0,
        user_agent: str = "ScholarFlow/0.2",
        min_pdf_size_bytes: int = 1024,
    ) -> None:
        """
        初始化下载器。

        参数：
            timeout:
                单次请求超时时间。

            max_retries:
                每个 URL 最大重试次数。

            retry_sleep:
                失败后的等待时间。

            user_agent:
                请求头中的 User-Agent。

            min_pdf_size_bytes:
                最小 PDF 文件大小。
                太小的文件通常是错误页或空文件。
        """
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_sleep = retry_sleep
        self.user_agent = user_agent
        self.min_pdf_size_bytes = min_pdf_size_bytes

        self.paper_repo = PaperRepository()

    async def list_candidate_papers(
        self,
        limit: int = 20,
        include_already_downloaded: bool = False,
    ) -> list[dict[str, Any]]:
        """
        从数据库中筛选可以尝试下载 PDF 的文献。

        有直链或可查询的文献编号即可尝试，开放性由实际来源决定。
        默认跳过已有本地路径的文献。
        """
        await init_db()

        conditions = [
            "(NULLIF(pdf_url, '') IS NOT NULL OR NULLIF(pmcid, '') IS NOT NULL "
            "OR NULLIF(pmid, '') IS NOT NULL OR NULLIF(doi, '') IS NOT NULL)",
        ]

        if not include_already_downloaded:
            conditions.append(
                "(local_pdf_path IS NULL OR local_pdf_path = '')"
            )

        where_sql = " AND ".join(conditions)

        async with async_session_factory() as session:
            result = await session.execute(
                sa_text(
                    f"""
                    SELECT *
                    FROM papers
                    WHERE {where_sql}
                    ORDER BY is_open_access DESC, domain_score DESC, year DESC, id ASC
                    LIMIT :limit;
                    """
                ),
                {"limit": limit},
            )
            rows = result.fetchall()

        return [dict(row._mapping) for row in rows]

    async def download_for_paper(
        self,
        paper: dict[str, Any],
        overwrite: bool = False,
    ) -> PdfDownloadResult:
        """
        为单篇文献下载 PDF。

        参数：
            paper:
                papers 表中的一行记录。

            overwrite:
                如果本地已有 PDF，是否覆盖。
        """
        paper_id = int(paper["id"])
        title = str(paper["title"])
        doi = paper.get("doi")
        existing_local_pdf_path = paper.get("local_pdf_path")

        if existing_file(existing_local_pdf_path) and not overwrite:
            return PdfDownloadResult(
                paper_id=paper_id,
                success=True,
                status="skipped",
                message="该文献已有本地 PDF，跳过下载。",
                local_pdf_path=existing_local_pdf_path,
            )

        final_pdf_path = get_pdf_path(
            paper_id=paper_id,
            title=title,
            doi=doi,
        )
        replacing = bool(existing_local_pdf_path or paper.get("local_text_path") or
                         paper.get("status") in {"parsed", "chunked", "indexed"})
        if replacing:
            # Keep the current PDF and text visible while preparing another indexed revision.
            final_pdf_path = final_pdf_path.with_name(f"paper_{paper_id}_{uuid.uuid4().hex}.pdf")

        attempted: set[tuple[str, bool]] = set()
        errors: list[str] = []
        discovery_errors: list[str] = []
        access_denials: list[str] = []
        landing_pages: list[str] = []
        osf_primary = None
        osf_notice = None
        archive_notice = None
        archive_checked = False
        openalex_checked = False
        cached_pdf = None
        for source in ("given", "osf", "archive", "discovery", "openalex_cache"):
            if source == "given":
                candidate_urls = self.build_candidate_pdf_urls(paper)
            elif source == "osf":
                osf_primary, lookup_errors = await self._discover_osf_primary_file(paper)
                discovery_errors.extend(lookup_errors)
                if osf_primary and osf_primary.file_type not in (None, "pdf"):
                    kind = "DOCX（Word）" if osf_primary.file_type == "docx" else osf_primary.file_type.upper()
                    osf_notice = f"OSF 此版本的公开主文件为 {kind}，其他来源未查到同版本 PDF。"
                    candidate_urls = []
                else:
                    candidate_urls = [osf_primary.download_url] if osf_primary and osf_primary.download_url else []
            elif source == "archive":
                paper, candidate_urls, archive_notice, lookup_errors = await self._discover_pmc_archive(paper)
                archive_checked = archive_notice is not None
                discovery_errors.extend(lookup_errors)
            elif source == "discovery":
                candidate_urls, lookup_errors, cached_pdf = await self._discover_pdf_urls(paper)
                discovery_errors.extend(lookup_errors)
                identifiers = paper_identifiers(paper.get("doi"), paper.get("pmid"))
                openalex_checked = bool(identifiers) and not any(error.startswith("OpenAlex ") for error in lookup_errors)
                if osf_primary:
                    # 已核实 DOI 落地页的官方主文件，仍保留其他仓储的 PDF 入口。
                    candidate_urls = [url for url in candidate_urls if not url.startswith(("https://doi.org/", "http://doi.org/", "https://dx.doi.org/"))]
            else:
                if not cached_pdf:
                    continue
                api_key = get_config().openalex_api_key
                if not api_key:
                    access_denials.append("OpenAlex 收录了该文献的 PDF；在 .env 配置 OPENALEX_API_KEY 后可重试。")
                    continue
                candidate_urls = [cached_pdf]

            for url in candidate_urls:
                authenticated = source == "openalex_cache"
                attempt_key = (url, authenticated)
                if attempt_key in attempted:
                    continue
                attempted.add(attempt_key)
                temp_path = None
                try:
                    if authenticated:
                        temp_path = await asyncio.to_thread(self._download_url_to_temp_file, url, openalex_key=api_key)
                    else:
                        temp_path = await asyncio.to_thread(self._download_url_to_temp_file, url)
                    file_size = temp_path.stat().st_size
                    if file_size < self.min_pdf_size_bytes or not is_probably_pdf(temp_path):
                        raise ValueError("返回的内容不是有效 PDF")

                    sha256 = await asyncio.to_thread(calculate_sha256, temp_path)
                    final_pdf_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(temp_path), str(final_pdf_path))
                except (OSError, ValueError, RuntimeError) as exc:
                    try:
                        host = urlsplit(url).hostname
                    except ValueError:
                        host = None
                    if isinstance(exc, PdfLandingPage):
                        details = landing_pages
                    elif isinstance(exc, PdfAccessDenied):
                        details = access_denials
                    else:
                        details = errors
                    details.append(f"{host or '全文链接'}：{exc}")
                    continue
                finally:
                    if temp_path is not None:
                        temp_path.unlink(missing_ok=True)

                relative_path = get_relative_path(final_pdf_path)
                if replacing:
                    # Import locally: pipeline_service uses this resolver for downloads.
                    from app.services.pipeline_service import publish_replacement_pdf

                    async def set_step(step: str, _label: str) -> None:
                        if paper_id in active_pipelines:
                            active_pipelines[paper_id] = step
                        await self.paper_repo.update_pipeline_progress(paper_id, step=step, clear_error=True)

                    try:
                        await publish_replacement_pdf(paper, final_pdf_path, set_step)
                    except Exception as exc:
                        message = f"替换 PDF 未完成：{exc}"
                        await self.paper_repo.update_pipeline_progress(paper_id, step="failed", error=message)
                        return PdfDownloadResult(paper_id=paper_id, success=False, status="failed", message=message)
                else:
                    await self.paper_repo.update_file_paths(
                        paper_id=paper_id, local_pdf_path=relative_path, status="pdf_downloaded",
                    )
                return PdfDownloadResult(
                    paper_id=paper_id, success=True, status="replaced" if replacing else "success",
                    message="新版 PDF 已下载并完成索引。" if replacing else "PDF 下载成功。",
                    source_url=url, local_pdf_path=relative_path, file_size_bytes=file_size, sha256=sha256,
                )

        no_public_pdf = not errors and (bool(osf_notice) or (archive_checked and openalex_checked) or not discovery_errors)
        details = [notice for notice in (osf_notice, archive_notice) if notice] + access_denials + errors + discovery_errors + landing_pages
        return PdfDownloadResult(
            paper_id=paper_id,
            success=False,
            status="no_url" if no_public_pdf else "failed",
            message="；".join(dict.fromkeys(details)) or "未找到可下载的开放获取 PDF。",
        )

    async def _discover_osf_primary_file(self, paper: dict[str, Any]) -> tuple[OsfPrimaryFile | None, list[str]]:
        doi = paper.get("doi")
        if not osf_preprint_id(doi):
            return None, []
        try:
            async with httpx.AsyncClient(timeout=12.0, headers={"User-Agent": self.user_agent}) as client:
                return await osf_primary_file(client, doi), []
        except (httpx.HTTPError, ValueError) as exc:
            return None, [f"OSF 主文件查询失败（{describe_http_failure(exc)}）"]

    async def _discover_pmc_archive(self, paper: dict[str, Any]) -> tuple[dict, list[str], str | None, list[str]]:
        ids = paper_identifiers(paper.get("doi"), paper.get("pmid"), paper.get("pmcid"))
        pmcid = normalize_pmcid(paper.get("pmcid"))
        pmid = ids.get("pmid")
        if not (pmcid or pmid):
            return paper, [], None, []
        async with httpx.AsyncClient(timeout=8.0, headers={"User-Agent": self.user_agent}) as client:
            if not pmcid and pmid:
                try:
                    pmcid = await linked_pmcid(client, pmid, get_config().pubmed_api_key)
                except (httpx.HTTPError, ValueError) as exc:
                    return paper, [], None, [f"NCBI 全文档案查询失败（{describe_http_failure(exc)}）"]
                if not pmcid:
                    return paper, [], "NCBI 未找到对应的 PMC 全文档案。", []
                if not await self.paper_repo.fill_missing_pmcid(paper["id"], pmcid):
                    return paper, [], None, ["NCBI 全文档案号与文献库中的记录冲突，未关联文件。"]
                paper = {**paper, "pmcid": pmcid}
            try:
                urls = await archive_pdf_urls(client, pmcid, doi=ids.get("doi"), pmid=pmid)
                notice = None if urls else "已找到 PMC 档案编号，但官方开放数据集未提供此文献的 PDF。"
                return paper, urls, notice, []
            except (httpx.HTTPError, ValueError) as exc:
                return paper, [], None, [f"PMC 开放数据集查询失败（{describe_http_failure(exc)}）"]

    async def _discover_pdf_urls(self, paper: dict[str, Any]) -> tuple[list[str], list[str], str | None]:
        """查找与该文献身份一致的其他公开来源。"""
        ids = paper_identifiers(paper.get("doi"), paper.get("pmid"), paper.get("pmcid"))
        doi, pmid = ids.get("doi"), ids.get("pmid")
        if not doi and not pmid:
            return [], [], None
        async with httpx.AsyncClient(timeout=8.0, headers={"User-Agent": self.user_agent}) as client:
            archive_errors = []

            async def add_archive_candidates(urls: list[str], identity: dict[str, str]) -> None:
                if identity.get("pmcid") and not ids.get("pmcid"):
                    try:
                        urls.extend(await archive_pdf_urls(client, identity["pmcid"], doi=doi, pmid=pmid))
                    except (httpx.HTTPError, ValueError) as exc:
                        # A secondary lookup must not discard a provider's direct links or cached PDF.
                        archive_errors.append(f"PMC 开放数据集查询失败（{describe_http_failure(exc)}）")

            async def europe_pmc():
                query = f'DOI:"{doi}"' if doi else f"EXT_ID:{pmid} AND SRC:MED"
                response = await client.get(
                    "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                    params={"query": query, "resultType": "core", "format": "json", "pageSize": 3},
                )
                response.raise_for_status()
                urls = []
                for item in response.json().get("resultList", {}).get("result", []):
                    identity = paper_identifiers(item.get("doi"), item.get("pmid") or item.get("id"), item.get("pmcid"))
                    if not matching_paper_identifiers(ids, identity):
                        continue
                    if item.get("isOpenAccess") == "Y" and (pdf := extract_pdf_url(item)):
                        urls.append(pdf)
                    await add_archive_candidates(urls, identity)
                return urls, None

            async def openalex():
                work_id = f"https://doi.org/{quote(doi)}" if doi else f"pmid:{pmid}"
                response = await client.get(f"https://api.openalex.org/works/{work_id}")
                if response.status_code == 404:
                    return [], None
                response.raise_for_status()
                work = response.json()
                work_ids = work.get("ids") or {}
                identity = paper_identifiers(work.get("doi"), work_ids.get("pmid"), work_ids.get("pmcid"))
                # The endpoint was addressed by DOI/PMID, but never accept conflicting returned identifiers.
                if any(ids[field] != identity[field] for field in ids.keys() & identity.keys()):
                    return [], None
                urls = openalex_pdf_urls(work)
                cached = openalex_cached_pdf_url(work) if matching_paper_identifiers(ids, identity) else None
                await add_archive_candidates(urls, identity)
                return urls, cached

            results = await asyncio.gather(europe_pmc(), openalex(), return_exceptions=True)

        urls, errors = [], []
        cached_pdf = None
        for provider, result in zip(("Europe PMC", "OpenAlex"), results):
            if isinstance(result, (httpx.HTTPError, ValueError)):
                errors.append(f"{provider} 开放全文查询失败（{describe_http_failure(result)}）")
            elif isinstance(result, BaseException):
                raise result
            else:
                source_urls, source_cache = result
                urls.extend(source_urls)
                cached_pdf = cached_pdf or source_cache
        return urls, errors + list(dict.fromkeys(archive_errors)), cached_pdf

    async def download_batch(
        self,
        limit: int = 10,
        overwrite: bool = False,
        include_already_downloaded: bool = False,
    ) -> list[PdfDownloadResult]:
        """
        批量下载开放获取 PDF。

        参数：
            limit:
                最多处理多少篇文献。

            overwrite:
                是否覆盖已有 PDF。

            include_already_downloaded:
                是否把已有 local_pdf_path 的文献也纳入候选。
        """
        papers = await self.list_candidate_papers(
            limit=limit,
            include_already_downloaded=include_already_downloaded,
        )

        results: list[PdfDownloadResult] = []

        for paper in papers:
            paper_id = paper["id"]
            if paper_id in active_pipelines:
                results.append(PdfDownloadResult(paper_id, True, "skipped", "这篇文献正在处理。"))
                continue
            active_pipelines[paper_id] = "downloading_pdf"
            try:
                current = await self.paper_repo.get_paper(paper_id)
                if current is None:
                    results.append(PdfDownloadResult(paper_id, False, "failed", "文献记录不存在。"))
                else:
                    results.append(await self.download_for_paper(paper=current, overwrite=overwrite))
            finally:
                active_pipelines.pop(paper_id, None)

        return results

    def build_candidate_pdf_urls(
        self,
        paper: dict[str, Any],
    ) -> list[str]:
        """
        根据文献信息构造候选 PDF URL。

        保留来源所提供的显式链接。PMCID 对应的文件由官方数据集发现。
        """
        pdf_url = paper.get("pdf_url")
        return [str(pdf_url)] if pdf_url else []

    def _download_url_to_temp_file(
        self,
        url: str,
        *,
        openalex_key: str | None = None,
    ) -> Path:
        """
        下载 URL 内容到临时文件。

        返回：
            临时文件路径。

        说明：
            这里使用流式写入，避免一次性把大 PDF 读入内存。
        """
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/pdf,application/octet-stream,*/*",
        }
        if openalex_key:
            if not is_openalex_content_pdf(url):
                raise ValueError("OpenAlex API Key 只能用于官方 PDF 下载端点。")
            headers["Authorization"] = f"Bearer {openalex_key}"
        # 同一 IP 可能服务多个 HTTPS 域名，禁止跨域名重用已握手的连接。
        limits = httpx.Limits(max_keepalive_connections=0)
        with httpx.Client(timeout=httpx.Timeout(self.timeout, connect=min(8, self.timeout)), limits=limits) as client:
            attempts = 1 if openalex_key else max(1, self.max_retries)
            for attempt in range(1, attempts + 1):
                temp_path = None
                try:
                    with open_public_pdf_response(client, url, headers) as response:
                        chunks = response.iter_bytes(64 * 1024)
                        first = next(chunks, b"")
                        content_type = response.headers.get("content-type", "").lower()
                        if not first.startswith(b"%PDF") and (
                            "text/html" in content_type
                            or first.lstrip().lower().startswith((b"<!doctype html", b"<html"))
                        ):
                            raise PdfLandingPage("该链接只返回文献网页，未提供 PDF 文件。")
                        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as file:
                            temp_path = Path(file.name)
                            file.write(first)
                            for chunk in chunks:
                                file.write(chunk)
                except (OSError, ValueError, httpx.HTTPError) as exc:
                    if temp_path is not None:
                        temp_path.unlink(missing_ok=True)
                    retryable = isinstance(exc, httpx.RequestError) or (
                        isinstance(exc, httpx.HTTPStatusError)
                        and (exc.response.status_code == 429 or exc.response.status_code >= 500)
                    )
                    if retryable and attempt < attempts:
                        time.sleep(self.retry_sleep * attempt)
                        continue
                    if isinstance(exc, httpx.HTTPError):
                        reason = describe_http_failure(exc)
                        final_host = exc.request.headers.get("host") or exc.request.url.host
                        if final_host and final_host != urlsplit(url).hostname:
                            reason = f"{reason}（{final_host}）"
                        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {401, 403}:
                            if openalex_key:
                                raise PdfAccessDenied(f"OpenAlex 未授权下载（HTTP {exc.response.status_code}），请检查 API Key 是否已激活。") from exc
                            raise PdfAccessDenied(f"来源拒绝自动下载：{reason}") from exc
                        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429 and openalex_key:
                            raise RuntimeError("OpenAlex 下载接口限流或额度不足，请检查 API 用量。") from exc
                        raise RuntimeError(reason) from exc
                    raise
                assert temp_path is not None
                return temp_path
        raise RuntimeError("PDF 下载未完成。")
