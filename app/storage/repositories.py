"""
repositories.py

数据访问层 Repository Layer（PostgreSQL + SQLAlchemy async）。

作用：
1. 封装数据库增删改查；
2. 使用 SQLAlchemy async session；
3. 提供 CrawlTask / Paper / Chunk / Compound / Spectrum 访问接口。
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from app.storage.database import async_session_factory
from app.storage.models import (
    Chunk,
    Compound,
    CrawlTask,
    Paper,
    Spectrum,
)


# ============================================================
# 工具函数
# ============================================================

def normalize_doi(doi: Optional[str]) -> Optional[str]:
    """标准化 DOI。"""
    if not doi:
        return None
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", doi.strip(), flags=re.IGNORECASE)
    value = value.strip().lower()
    return value or None


def paper_identifiers(doi=None, pmid=None, pmcid=None) -> dict[str, str]:
    """统一数据库、搜索源与工具使用的文献标识。"""
    keys = {}
    value = normalize_doi(doi)
    if value and re.fullmatch(r"10\.\d{4,9}/\S+", value):
        keys["doi"] = value
    for field, raw in (("pmid", pmid), ("pmcid", pmcid)):
        tail = str(raw or "").strip().rstrip("/").rsplit("/", 1)[-1]
        if field == "pmcid":
            tail = re.sub(r"^PMC", "", tail, flags=re.IGNORECASE)
        if re.fullmatch(r"[0-9]+", tail):
            keys[field] = tail
    return keys


def matching_paper_identifiers(left: dict[str, str], right: dict[str, str]) -> bool:
    shared = left.keys() & right.keys()
    return bool(shared) and all(left[field] == right[field] for field in shared)


def paper_identifier_filters(values: dict[str, set[str]]) -> list:
    """查找规范值以及旧记录里的 PubMed/PMC URL 形式。"""
    filters = []
    for field, keys in values.items():
        if not keys:
            continue
        column = getattr(Paper, field)
        if field != "doi":
            column = func.regexp_replace(func.rtrim(column, "/"), "^.*/", "")
            if field == "pmcid":
                column = func.regexp_replace(func.upper(column), "^PMC", "")
        filters.append(column.in_(keys))
    return filters


def to_json(value: Any) -> Optional[str]:
    """将 Python 对象转换成 JSON 字符串。"""
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _row_to_dict(row) -> dict[str, Any]:
    """将 ORM 实例转为普通 dict。"""
    if row is None:
        return {}
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}


# ============================================================
# 1. 采集任务 Repository
# ============================================================

class CrawlTaskRepository:

    async def create_task(
        self,
        query: str,
        task_type: str = "literature",
        sources: Optional[list[str]] = None,
        max_results: int = 20,
    ) -> int:
        async with async_session_factory() as session:
            task = CrawlTask(
                query=query,
                task_type=task_type,
                sources_json=to_json(sources),
                max_results=max_results,
                status="pending",
            )
            session.add(task)
            await session.commit()
            return task.id

    async def update_status(
        self,
        task_id: int,
        status: str,
        success_count: Optional[int] = None,
        failed_count: Optional[int] = None,
        error_message: Optional[str] = None,
        finish: bool = False,
    ) -> None:
        async with async_session_factory() as session:
            values = {"status": status}
            if success_count is not None:
                values["success_count"] = success_count
            if failed_count is not None:
                values["failed_count"] = failed_count
            if error_message is not None:
                values["error_message"] = error_message
            if finish:
                from sqlalchemy import func
                values["finished_at"] = func.now()

            stmt = update(CrawlTask).where(CrawlTask.id == task_id).values(**values)
            await session.execute(stmt)
            await session.commit()

    async def get_task(self, task_id: int) -> Optional[dict[str, Any]]:
        async with async_session_factory() as session:
            result = await session.execute(
                select(CrawlTask).where(CrawlTask.id == task_id)
            )
            row = result.scalar_one_or_none()
            return _row_to_dict(row) if row else None


# ============================================================
# 2. 文献 Repository
# ============================================================

class PaperRepository:

    async def upsert_paper(
        self,
        title: str,
        abstract: Optional[str] = None,
        authors: Optional[list[str]] = None,
        author_affiliations: Optional[list[dict]] = None,
        year: Optional[int] = None,
        journal: Optional[str] = None,
        doi: Optional[str] = None,
        pmid: Optional[str] = None,
        pmcid: Optional[str] = None,
        crossref_id: Optional[str] = None,
        source: Optional[str] = None,
        url: Optional[str] = None,
        pdf_url: Optional[str] = None,
        license: Optional[str] = None,
        is_open_access: int = 0,
        citation_count: Optional[int] = None,
        domain_score: float = 0.0,
        status: str = "metadata_only",
        crawl_task_id: Optional[int] = None,
    ) -> int:
        """
        插入或更新文献（原子 upsert）。

        仅合并可靠标识一致的文献。同名或出版年份相同不是版本标识。

        authors_json 存储采用 [{"name": "..."}] 格式，
        若提供 author_affiliations 则直接使用，否则从 authors (list[str]) 转换。
        """
        identifiers = paper_identifiers(doi, pmid, pmcid)
        normalized_doi = identifiers.get("doi")
        pmid = identifiers.get("pmid")
        pmcid = f"PMC{identifiers['pmcid']}" if "pmcid" in identifiers else None

        # 构建 authors_json（list[dict] with name）
        if author_affiliations:
            authors_json_value = json.dumps(author_affiliations, ensure_ascii=False)
        elif authors:
            authors_json_value = json.dumps(
                [{"name": n} for n in authors],
                ensure_ascii=False,
            )
        else:
            authors_json_value = None

        async with async_session_factory() as session:
            existing = await self._find_existing_paper(session, identifiers)

            if existing is not None:
                # 更新已有记录
                values = {
                    "abstract": abstract or existing.abstract,
                    "authors_json": authors_json_value or existing.authors_json,
                    "year": year or existing.year,
                    "journal": journal or existing.journal,
                    "doi": normalized_doi or existing.doi,
                    "pmid": existing.pmid or pmid,
                    "pmcid": existing.pmcid or pmcid,
                    "crossref_id": crossref_id or existing.crossref_id,
                    "source": source or existing.source,
                    "url": url or existing.url,
                    "pdf_url": pdf_url or existing.pdf_url,
                    "license": license or existing.license,
                    "is_open_access": max(is_open_access, existing.is_open_access),
                    "citation_count": citation_count if citation_count is not None else existing.citation_count,
                    "domain_score": max(domain_score, existing.domain_score),
                    "crawl_task_id": crawl_task_id or existing.crawl_task_id,
                }
                # 状态优先级：indexed > chunked > parsed > pdf_downloaded > metadata_only
                status_priority = {
                    "indexed": 5, "chunked": 4, "parsed": 3,
                    "pdf_downloaded": 2, "metadata_only": 1, "failed": 0,
                }
                old_pri = status_priority.get(existing.status, 0)
                new_pri = status_priority.get(status, 0)
                if new_pri >= old_pri:
                    values["status"] = status

                stmt = update(Paper).where(Paper.id == existing.id).values(**values)
                await session.execute(stmt)
                await session.commit()
                return existing.id
            else:
                paper = Paper(
                    title=title,
                    abstract=abstract,
                    authors_json=authors_json_value,
                    year=year,
                    journal=journal,
                    doi=normalized_doi,
                    pmid=pmid,
                    pmcid=pmcid,
                    crossref_id=crossref_id,
                    source=source,
                    url=url,
                    pdf_url=pdf_url,
                    license=license,
                    is_open_access=is_open_access,
                    citation_count=citation_count,
                    domain_score=domain_score,
                    status=status,
                    crawl_task_id=crawl_task_id,
                )
                session.add(paper)
                await session.commit()
                return paper.id

    async def _find_existing_paper(self, session, identifiers: dict[str, str]) -> Optional[Paper]:
        if not identifiers:
            return None
        filters = paper_identifier_filters({field: {key} for field, key in identifiers.items()})
        matches = (await session.scalars(select(Paper).where(or_(*filters)))).all()
        if not matches:
            return None
        if len(matches) != 1 or not matching_paper_identifiers(
            identifiers, paper_identifiers(matches[0].doi, matches[0].pmid, matches[0].pmcid),
        ):
            raise ValueError("文献标识与现有记录冲突，无法安全合并。")
        return matches[0]

    async def get_paper(self, paper_id: int) -> Optional[dict[str, Any]]:
        async with async_session_factory() as session:
            result = await session.execute(
                select(Paper).where(Paper.id == paper_id)
            )
            row = result.scalar_one_or_none()
            return _row_to_dict(row) if row else None

    async def update_pipeline_progress(
        self,
        paper_id: int,
        step: Optional[str] = None,
        error: Optional[str] = None,
        clear_error: bool = False,
    ) -> None:
        """更新论文处理流水线进度。"""
        async with async_session_factory() as session:
            values: dict[str, Any] = {}
            if step is not None:
                values["pipeline_step"] = step
            if error is not None:
                values["pipeline_error"] = error[:500]
            if clear_error:
                values["pipeline_error"] = None

            if not values:
                return

            stmt = update(Paper).where(Paper.id == paper_id).values(**values)
            await session.execute(stmt)
            await session.commit()

    async def list_papers(
        self,
        limit: int = 20,
        offset: int = 0,
        min_domain_score: Optional[float] = None,
        status: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        async with async_session_factory() as session:
            stmt = select(Paper).where(*self._list_filters(status, min_domain_score))
            stmt = stmt.order_by(Paper.year.desc(), Paper.id.desc()).limit(limit).offset(offset)
            result = await session.execute(stmt)
            return [_row_to_dict(row) for row in result.scalars().all()]

    @staticmethod
    def _list_filters(status: str | None, min_domain_score: float | None) -> list:
        conditions = []
        if status is not None:
            conditions.append(Paper.status == status)
        if min_domain_score is not None:
            conditions.append(Paper.domain_score >= min_domain_score)
        return conditions

    async def count_papers(self, status: str | None = None, min_domain_score: float | None = None) -> int:
        async with async_session_factory() as session:
            count = await session.scalar(select(func.count(Paper.id)).where(*self._list_filters(status, min_domain_score)))
            return int(count or 0)

    async def get_embedding_chunk_ids(self, paper_id: int) -> list[int]:
        async with async_session_factory() as session:
            result = await session.scalars(select(Chunk.id).where(Chunk.paper_id == paper_id))
            return list(result)

    async def attach_pdf(self, paper_id: int, relative_path: str) -> None:
        """替换 PDF 后从解析阶段重新开始。"""
        async with async_session_factory() as session:
            await session.execute(update(Paper).where(Paper.id == paper_id).values(
                local_pdf_path=relative_path, local_text_path=None, status="pdf_downloaded",
            ))
            await session.commit()

    async def update_file_paths(
        self,
        paper_id: int,
        local_pdf_path: Optional[str] = None,
        local_text_path: Optional[str] = None,
        status: Optional[str] = None,
    ) -> None:
        async with async_session_factory() as session:
            values = {}
            if local_pdf_path is not None:
                values["local_pdf_path"] = local_pdf_path
            if local_text_path is not None:
                values["local_text_path"] = local_text_path
            if status is not None:
                values["status"] = status
            if values:
                stmt = update(Paper).where(Paper.id == paper_id).values(**values)
                await session.execute(stmt)
                await session.commit()

    async def fill_missing_pmcid(self, paper_id: int, pmcid: str) -> bool:
        """Remember a verified cross-reference without overwriting another accession."""
        accession = paper_identifiers(pmcid=pmcid).get("pmcid")
        if not accession:
            return False
        async with async_session_factory() as session:
            paper = await session.get(Paper, paper_id, with_for_update=True)
            if paper is None:
                return False
            if paper.pmcid:
                return paper_identifiers(pmcid=paper.pmcid) == paper_identifiers(pmcid=pmcid)
            filters = paper_identifier_filters({"pmcid": {accession}})
            if await session.scalar(select(Paper.id).where(Paper.id != paper_id, *filters).limit(1)):
                return False
            paper.pmcid = f"PMC{accession}"
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return False
            return True

    async def update_title(self, paper_id: int, title: str) -> None:
        """更新文献标题（从 PDF metadata 同步）。"""
        async with async_session_factory() as session:
            stmt = update(Paper).where(Paper.id == paper_id).values(title=title)
            await session.execute(stmt)
            await session.commit()

    async def delete_paper(self, paper_id: int) -> bool:
        """删除文献记录及关联的 chunks（数据库级联删除）。"""
        async with async_session_factory() as session:
            result = await session.execute(
                select(Paper).where(Paper.id == paper_id)
            )
            paper = result.scalar_one_or_none()
            if paper is None:
                return False
            await session.delete(paper)
            await session.commit()
            return True

    async def get_all_paper_ids(self) -> list[dict[str, Any]]:
        """获取所有文献 ID 及文件路径，用于批量清理。"""
        async with async_session_factory() as session:
            result = await session.execute(
                select(Paper.id, Paper.local_pdf_path, Paper.local_text_path)
            )
            rows = result.all()
            return [
                {
                    "id": row[0],
                    "local_pdf_path": row[1],
                    "local_text_path": row[2],
                }
                for row in rows
            ]

    async def delete_all_papers(self) -> int:
        """删除所有文献记录（级联删除 chunks），返回删除数量。"""
        async with async_session_factory() as session:
            result = await session.execute(select(Paper.id))
            count = len(result.all())
            await session.execute(Paper.__table__.delete())
            await session.commit()
            return count


# ============================================================
# 3. Chunk Repository
# ============================================================

class ChunkRepository:

    async def add_chunk(
        self,
        paper_id: int,
        chunk_index: int,
        text: str,
        section_title: Optional[str] = None,
        page_start: Optional[int] = None,
        page_end: Optional[int] = None,
        token_count: Optional[int] = None,
    ) -> int:
        async with async_session_factory() as session:
            stmt = pg_insert(Chunk).values(
                paper_id=paper_id,
                chunk_index=chunk_index,
                text=text,
                section_title=section_title,
                page_start=page_start,
                page_end=page_end,
                token_count=token_count,
            ).on_conflict_do_update(
                constraint="uq_chunks_paper_chunk",
                set_={
                    "section_title": section_title,
                    "page_start": page_start,
                    "page_end": page_end,
                    "text": text,
                    "token_count": token_count,
                    "embedding_status": "pending",
                },
            )
            await session.execute(stmt)
            await session.commit()

            # 查询实际 id
            result = await session.execute(
                select(Chunk.id).where(
                    Chunk.paper_id == paper_id,
                    Chunk.chunk_index == chunk_index,
                )
            )
            chunk_id = result.scalar_one()
            return chunk_id

    async def list_chunks_by_paper(self, paper_id: int) -> list[dict[str, Any]]:
        async with async_session_factory() as session:
            result = await session.execute(
                select(Chunk)
                .where(Chunk.paper_id == paper_id)
                .order_by(Chunk.chunk_index.asc())
            )
            return [_row_to_dict(row) for row in result.scalars().all()]

    async def list_pending_embedding_chunks(
        self, limit: int = 100
    ) -> list[dict[str, Any]]:
        async with async_session_factory() as session:
            result = await session.execute(
                select(Chunk)
                .where(Chunk.embedding_status == "pending")
                .order_by(Chunk.id.asc())
                .limit(limit)
            )
            return [_row_to_dict(row) for row in result.scalars().all()]

    async def mark_embedded(self, chunk_id: int, faiss_vector_id: int) -> None:
        async with async_session_factory() as session:
            stmt = (
                update(Chunk)
                .where(Chunk.id == chunk_id)
                .values(embedding_status="embedded", faiss_vector_id=faiss_vector_id)
            )
            await session.execute(stmt)
            await session.commit()


# ============================================================
# 4. Compound Repository
# ============================================================

class CompoundRepository:

    async def get_compound(self, compound_id: int) -> Optional[dict[str, Any]]:
        async with async_session_factory() as session:
            result = await session.execute(
                select(Compound).where(Compound.id == compound_id)
            )
            row = result.scalar_one_or_none()
            return _row_to_dict(row) if row else None


# ============================================================
# 5. Spectrum Repository
# ============================================================

class SpectrumRepository:

    async def search_by_precursor_mz(
        self,
        precursor_mz: float,
        tolerance: float = 0.01,
        ion_mode: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        return []


class ProtocolRepository:
    """研究协议数据访问层。"""

    async def create_protocol(
        self,
        project_name: str,
        raw_question: str,
        pico_json: str | None = None,
        keywords_en: str | None = None,
        keywords_zh: str | None = None,
        search_query: str | None = None,
        inclusion_criteria: str | None = None,
        exclusion_criteria: str | None = None,
        time_from: int | None = None,
        time_to: int | None = None,
        languages: str | None = None,
        study_types: str | None = None,
        data_sources: str | None = None,
    ) -> int:
        """创建研究协议，返回 protocol_id。"""
        from app.storage.models import ResearchProtocol

        async with async_session_factory() as session:
            protocol = ResearchProtocol(
                project_name=project_name,
                raw_question=raw_question,
                pico_json=pico_json,
                keywords_en=keywords_en,
                keywords_zh=keywords_zh,
                search_query=search_query,
                inclusion_criteria=inclusion_criteria,
                exclusion_criteria=exclusion_criteria,
                time_from=time_from,
                time_to=time_to,
                languages=languages,
                study_types=study_types,
                data_sources=data_sources,
                status="draft",
            )
            session.add(protocol)
            await session.commit()
            return protocol.id

    async def get_protocol(self, protocol_id: int) -> dict[str, Any] | None:
        """按 ID 获取协议。"""
        async with async_session_factory() as session:
            result = await session.execute(
                sa_text("SELECT * FROM research_protocols WHERE id = :id"),
                {"id": protocol_id},
            )
            row = result.fetchone()
            return dict(row._mapping) if row else None

    async def list_protocols(
        self,
        project_name: str | None = None,
        status: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """列出协议。"""
        conditions = []
        params: dict = {"limit": limit}

        if project_name:
            conditions.append("project_name = :project")
            params["project"] = project_name
        if status:
            conditions.append("status = :status")
            params["status"] = status

        where_sql = " AND ".join(conditions) if conditions else "1=1"
        sql = f"SELECT * FROM research_protocols WHERE {where_sql} ORDER BY created_at DESC LIMIT :limit"

        async with async_session_factory() as session:
            result = await session.execute(sa_text(sql), params)
            return [dict(row._mapping) for row in result.fetchall()]

    async def update_protocol(
        self,
        protocol_id: int,
        pico_json: str | None = None,
        keywords_en: str | None = None,
        keywords_zh: str | None = None,
        search_query: str | None = None,
        inclusion_criteria: str | None = None,
        exclusion_criteria: str | None = None,
        time_from: int | None = None,
        time_to: int | None = None,
        study_types: str | None = None,
        data_sources: str | None = None,
    ) -> bool:
        """更新协议字段（仅更新传入的非 None 字段）。协议更新后版本号 +1，状态回退为 draft。"""
        from app.storage.models import ResearchProtocol

        async with async_session_factory() as session:
            result = await session.execute(
                select(ResearchProtocol).where(ResearchProtocol.id == protocol_id)
            )
            protocol = result.scalar_one_or_none()
            if not protocol:
                return False

            # 仅更新传入的字段
            if pico_json is not None:
                protocol.pico_json = pico_json
            if keywords_en is not None:
                protocol.keywords_en = keywords_en
            if keywords_zh is not None:
                protocol.keywords_zh = keywords_zh
            if search_query is not None:
                protocol.search_query = search_query
            if inclusion_criteria is not None:
                protocol.inclusion_criteria = inclusion_criteria
            if exclusion_criteria is not None:
                protocol.exclusion_criteria = exclusion_criteria
            if time_from is not None:
                protocol.time_from = time_from
            if time_to is not None:
                protocol.time_to = time_to
            if study_types is not None:
                protocol.study_types = study_types
            if data_sources is not None:
                protocol.data_sources = data_sources

            # 版本 +1，状态重置
            protocol.version = (protocol.version or 1) + 1
            protocol.status = "draft"
            protocol.approved_at = None
            protocol.approved_by = None

            await session.commit()
            return True

    async def approve_protocol(self, protocol_id: int, approved_by: str = "system") -> bool:
        """批准协议。"""
        async with async_session_factory() as session:
            result = await session.execute(
                sa_text("""
                    UPDATE research_protocols
                    SET status = 'approved',
                        approved_at = CURRENT_TIMESTAMP,
                        approved_by = :approved_by,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = :id
                """),
                {"id": protocol_id, "approved_by": approved_by},
            )
            await session.commit()
            return result.rowcount > 0
