"""从 OSF 公开 API 查询预印本指定版本的主文件。"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

from app.storage.repositories import normalize_doi


_OSF_DOI = re.compile(r"10\.\d{4,9}/osf\.io/([a-z0-9]{5}(?:_v[1-9][0-9]*)?)")
_OSF_API = "https://api.osf.io/v2"


@dataclass(frozen=True)
class OsfPrimaryFile:
    file_type: str | None
    download_url: str | None


def osf_preprint_id(doi: str | None) -> str | None:
    match = _OSF_DOI.fullmatch(normalize_doi(doi) or "")
    return match.group(1) if match else None


def _read_record(response: httpx.Response) -> dict:
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise ValueError("OSF 记录响应格式无效。")
    return payload["data"]


async def osf_primary_file(client: httpx.AsyncClient, doi: str) -> OsfPrimaryFile | None:
    preprint_id = osf_preprint_id(doi)
    if preprint_id is None:
        return None

    response = await client.get(f"{_OSF_API}/preprints/{preprint_id}/")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    preprint = _read_record(response)
    record_id = preprint.get("id") or ""
    registered_doi = normalize_doi((preprint.get("links") or {}).get("preprint_doi"))
    expected_doi = normalize_doi(doi) or ""
    accept_latest = "_v" not in preprint_id
    if record_id != preprint_id and not (accept_latest and re.fullmatch(fr"{preprint_id}_v[1-9][0-9]*", record_id)):
        return None
    if registered_doi and registered_doi != expected_doi and not (
        accept_latest and re.fullmatch(fr"{re.escape(expected_doi)}_v[1-9][0-9]*", registered_doi)
    ):
        return None

    attributes = preprint.get("attributes") or {}
    if attributes.get("public") is not True or attributes.get("is_published") is not True or attributes.get("date_withdrawn"):
        return None

    primary = (preprint.get("relationships") or {}).get("primary_file") or {}
    file_ref = primary.get("data") or {}
    file_id = file_ref.get("id") or ""
    if file_ref.get("type") != "files" or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", file_id):
        return None

    response = await client.get(f"{_OSF_API}/files/{file_id}/")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    file = _read_record(response)
    if file.get("id") != file_id:
        return None

    attributes = file.get("attributes") or {}
    extension = re.search(r"\.([a-z0-9]{1,12})$", str(attributes.get("name") or "").lower())
    file_type = extension.group(1) if extension else None
    if file_type is None and attributes.get("content_type") == "application/pdf":
        file_type = "pdf"

    url = (file.get("links") or {}).get("download")
    if isinstance(url, str):
        try:
            target = httpx.URL(url)
            if target.scheme == "https" and target.host and not target.userinfo:
                return OsfPrimaryFile(file_type=file_type, download_url=url)
        except httpx.InvalidURL:
            pass
    return OsfPrimaryFile(file_type=file_type, download_url=None)
