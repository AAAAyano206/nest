"""AWS Signature Version 4（只做 S3 需要的那一部分）。

纯标准库实现，方便在没有 boto3 的小机器上跑 S3 兼容后端
（MinIO / Ceph / 各家对象存储都能用）。
"""

from __future__ import annotations

import hashlib
import hmac
import urllib.parse
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

ALGORITHM = "AWS4-HMAC-SHA256"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def signing_key(secret: str, datestamp: str, region: str, service: str = "s3") -> bytes:
    key = _hmac(("AWS4" + secret).encode("utf-8"), datestamp)
    key = _hmac(key, region)
    key = _hmac(key, service)
    return _hmac(key, "aws4_request")


def quote_path(path: str) -> str:
    return urllib.parse.quote(path, safe="/-_.~")


def canonical_query(params: Optional[Iterable[tuple]]) -> str:
    if not params:
        return ""
    pairs = sorted((str(k), str(v)) for k, v in params)
    return "&".join("%s=%s" % (urllib.parse.quote(k, safe="-_.~"), urllib.parse.quote(v, safe="-_.~")) for k, v in pairs)


def _canonical_headers(headers: Dict[str, str]) -> tuple:
    items = sorted((k.lower().strip(), " ".join(str(v).split())) for k, v in headers.items())
    canonical = "".join("%s:%s\n" % (k, v) for k, v in items)
    signed = ";".join(k for k, _ in items)
    return canonical, signed


def sign(
    method: str,
    url_host: str,
    path: str,
    payload: bytes = b"",
    access_key: str = "",
    secret_key: str = "",
    region: str = "us-east-1",
    service: str = "s3",
    query: Optional[Iterable[tuple]] = None,
    headers: Optional[Dict[str, str]] = None,
    when: Optional[datetime] = None,
) -> Dict[str, str]:
    """返回要附加到请求上的头（Authorization / x-amz-date / x-amz-content-sha256）。"""

    when = when or datetime.now(timezone.utc)
    amz_date = when.strftime("%Y%m%dT%H%M%SZ")
    datestamp = when.strftime("%Y%m%d")
    payload_hash = sha256_hex(payload)

    final: Dict[str, str] = {"host": url_host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    for key, value in (headers or {}).items():
        final[key.lower()] = str(value)
    canonical_headers, signed_headers = _canonical_headers(final)

    request = "\n".join(
        [
            method.upper(),
            quote_path(path) or "/",
            canonical_query(query),
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )
    scope = "%s/%s/%s/aws4_request" % (datestamp, region, service)
    string_to_sign = "\n".join([ALGORITHM, amz_date, scope, sha256_hex(request.encode("utf-8"))])

    key = signing_key(secret_key, datestamp, region, service)
    signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    final["authorization"] = "%s Credential=%s/%s, SignedHeaders=%s, Signature=%s" % (
        ALGORITHM,
        access_key,
        scope,
        signed_headers,
        signature,
    )
    return final
