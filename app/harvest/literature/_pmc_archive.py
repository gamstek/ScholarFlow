"""Official PubMed-to-PMC links and PDFs published in the PMC Open Data archive."""

import re
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote, urlsplit

import httpx

from app.storage.repositories import matching_paper_identifiers, paper_identifiers


PUBMED_LINKS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/elink.fcgi"
PMC_ARCHIVE = "https://pmc-oa-opendata.s3.amazonaws.com"


def normalize_pmcid(value) -> str:
    key = paper_identifiers(pmcid=value).get("pmcid")
    return f"PMC{key}" if key else ""


async def linked_pmcid(client: httpx.AsyncClient, pmid: str, api_key: str = "") -> str | None:
    params = {"dbfrom": "pubmed", "db": "pmc", "linkname": "pubmed_pmc", "id": pmid, "retmode": "json"}
    if api_key:
        params["api_key"] = api_key
    response = await client.get(PUBMED_LINKS, params=params)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("linksets"), list):
        raise ValueError("NCBI 文献关联结果格式无效。")
    matches = {
        normalize_pmcid(value)
        for group in payload["linksets"]
        if pmid in {str(value) for value in group.get("ids", [])}
        for linkset in group.get("linksetdbs", [])
        if linkset.get("linkname") == "pubmed_pmc"
        for value in linkset.get("links", [])
    } - {""}
    if len(matches) > 1:
        raise ValueError("NCBI 返回多个全文档案，无法确定对应版本。")
    return next(iter(matches), None)


def _archive_pdf_url(value, version: str) -> str | None:
    if not isinstance(value, str):
        return None
    target = urlsplit(value)
    if (target.scheme, target.netloc) not in {
        ("s3", "pmc-oa-opendata"), ("https", "pmc-oa-opendata.s3.amazonaws.com"),
    }:
        return None
    if unquote(target.path) != f"/{version}/{version}.pdf":
        return None
    return f"{PMC_ARCHIVE}/{quote(version)}/{quote(version)}.pdf"


async def archive_pdf_urls(
    client: httpx.AsyncClient, pmcid: str, *, doi: str | None = None, pmid: str | None = None,
) -> list[str]:
    """Use the published metadata index, checking identity before selecting a PDF."""
    pmcid = normalize_pmcid(pmcid)
    if not pmcid:
        return []
    response = await client.get(PMC_ARCHIVE, params={"list-type": "2", "prefix": f"metadata/{pmcid}.", "max-keys": 30})
    response.raise_for_status()
    try:
        listing = ET.fromstring(response.content)
    except ET.ParseError as exc:
        raise ValueError("PMC 开放数据集目录格式无效。") from exc
    if listing.tag.rsplit("}", 1)[-1] != "ListBucketResult" or listing.findtext("{*}IsTruncated") == "true":
        raise ValueError("PMC 开放数据集目录不完整。")

    requested = paper_identifiers(doi, pmid, pmcid)
    keys = [node.findtext("{*}Key", "") for node in listing.findall("{*}Contents")]
    pattern = re.compile(rf"metadata/({pmcid}\.([1-9][0-9]*))\.json")
    versions = sorted(((int(m[2]), m[1], key) for key in keys if (m := pattern.fullmatch(key))), reverse=True)
    published = []
    manuscripts = []
    for _, version, key in versions:
        document = await client.get(f"{PMC_ARCHIVE}/{quote(key, safe='/')}")
        if document.status_code == 404:
            continue  # The object can be withdrawn after the directory lookup.
        document.raise_for_status()
        metadata = document.json()
        if not isinstance(metadata, dict):
            raise ValueError("PMC 开放数据集记录格式无效。")
        identity = paper_identifiers(metadata.get("doi"), metadata.get("pmid"), metadata.get("pmcid"))
        if identity.get("pmcid") != requested["pmcid"] or not matching_paper_identifiers(requested, identity):
            continue
        pdf = _archive_pdf_url(metadata.get("pdf_url"), version)
        if pdf:
            (manuscripts if metadata.get("is_manuscript") else published).append(pdf)
    return published + manuscripts
