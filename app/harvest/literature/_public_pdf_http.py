"""使用已校验的公网地址下载全文，兼容透明代理的 Fake-IP 解析。"""

from __future__ import annotations

import ipaddress
import socket
from contextlib import contextmanager
from typing import Iterator

import httpx


_IP = ipaddress.IPv4Address | ipaddress.IPv6Address
_FAKE_IP_NETWORKS = (ipaddress.ip_network("198.18.0.0/15"), ipaddress.ip_network("2001:2::/48"))
_PUBLIC_DNS_ENDPOINTS = ("https://1.1.1.1/dns-query", "https://dns.google/resolve")


def _is_public(address: _IP) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast and not address.is_reserved


def _lookup_real_addresses(host: str) -> list[_IP]:
    """系统只返回 Fake-IP 时，通过 HTTPS 查询域名的真实地址。"""
    name = host.rstrip(".").lower()
    try:
        literal = ipaddress.ip_address(name)
    except ValueError:
        literal = None
    if literal is not None or "." not in name or name.endswith((".local", ".localhost", ".internal", ".home.arpa")):
        raise ValueError("PDF 链接未指向公开域名。")

    for endpoint in _PUBLIC_DNS_ENDPOINTS:
        for record, record_id in (("A", 1), ("AAAA", 28)):
            try:
                response = httpx.get(
                    endpoint, params={"name": name, "type": record},
                    headers={"Accept": "application/dns-json"}, timeout=4.0,
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or payload.get("Status") != 0:
                    continue
                addresses = [
                    ipaddress.ip_address(answer["data"])
                    for answer in payload.get("Answer", [])
                    if isinstance(answer, dict) and answer.get("type") == record_id
                ]
            except (httpx.HTTPError, KeyError, ValueError, TypeError):
                break
            if not addresses:
                continue
            if not all(_is_public(address) for address in addresses):
                raise ValueError("PDF 链接的真实 DNS 结果未指向公开站点。")
            return list(dict.fromkeys(addresses))
    raise ValueError("检测到代理 DNS 虚拟地址，但未能解析到真实公网地址。")


def _public_addresses(host: str, port: int) -> list[_IP]:
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError("无法解析 PDF 站点域名。") from exc
    addresses = list(dict.fromkeys(ipaddress.ip_address(record[4][0]) for record in records))
    if addresses and all(_is_public(address) for address in addresses):
        return addresses
    if addresses and all(any(address in net for net in _FAKE_IP_NETWORKS) for address in addresses):
        return _lookup_real_addresses(host)
    raise ValueError("PDF 链接未指向公开站点。")


def _checked_url(url: str | httpx.URL) -> httpx.URL:
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise ValueError("PDF 链接格式无效。") from exc
    if target.scheme not in {"http", "https"} or not target.raw_host or target.userinfo:
        raise ValueError("PDF 链接不是有效的公开 HTTP(S) 地址。")
    if target.port is not None and not 1 <= target.port <= 65535:
        raise ValueError("PDF 链接端口无效。")
    return target


def _send_pinned(client: httpx.Client, target: httpx.URL, headers: dict[str, str]) -> httpx.Response:
    host = target.raw_host.decode("ascii")
    port = target.port or (443 if target.scheme == "https" else 80)
    addresses = _public_addresses(host, port)
    last_error: httpx.RequestError | None = None
    for address in addresses[:4]:
        request = client.build_request(
            "GET", target.copy_with(host=str(address)),
            headers={**headers, "Host": target.netloc.decode("ascii")},
            extensions={"sni_hostname": host},
        )
        try:
            return client.send(request, stream=True, follow_redirects=False)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


@contextmanager
def open_public_pdf_response(
    client: httpx.Client, url: str, headers: dict[str, str],
) -> Iterator[httpx.Response]:
    """对重定向逐跳校验，并向实际校验过的地址发起请求。"""
    target = _checked_url(url)
    credential_origin = (target.scheme, target.raw_host, target.port)
    public_headers = {name: value for name, value in headers.items()
                      if name.lower() not in {"authorization", "proxy-authorization", "cookie"}}
    visited: set[httpx.URL] = set()
    for _ in range(7):
        if target in visited:
            break
        visited.add(target)
        request_headers = headers if (target.scheme, target.raw_host, target.port) == credential_origin else public_headers
        response = _send_pinned(client, target, request_headers)
        try:
            if response.has_redirect_location:
                try:
                    target = _checked_url(target.join(response.headers["location"]))
                except httpx.InvalidURL as exc:
                    raise ValueError("PDF 重定向地址格式无效。") from exc
                continue
            response.raise_for_status()
            yield response
            return
        finally:
            response.close()
    raise ValueError("PDF 链接重定向过多或出现循环。")


def describe_http_failure(exc: Exception) -> str:
    if isinstance(exc, httpx.ReadTimeout):
        return "等待站点响应超时"
    if isinstance(exc, httpx.TimeoutException):
        return "连接或请求超时"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"站点返回 HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.RequestError):
        return f"网络连接失败（{type(exc).__name__}）"
    return "站点响应格式无效"
