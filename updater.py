"""Fetch signed Windows installers from this application's GitHub releases."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


ACCELERATOR = "https://github.ywyz.tech/"
OFFICIAL_API = "https://api.github.com"
ASSET_NAME = "InvoiceSetup.exe"
WORKERS = 4
MIN_SEGMENT = 256 * 1024
BUFFER_SIZE = 128 * 1024
TIMEOUT = 25
API_TIMEOUT = 10
Progress = Callable[[int, int], None]


class UpdateError(Exception):
    """An update could not be obtained or verified."""


@dataclass(frozen=True)
class Release:
    version: str
    tag: str
    url: str
    size: int
    sha256: str
    name: str = ASSET_NAME


def _version(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value)
    if not match:
        raise UpdateError(f"版本号格式无法识别：{value!r}")
    return tuple(map(int, match.groups()))


def _origin(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise UpdateError("更新服务必须使用 HTTPS 地址。")
    return parsed.scheme, parsed.netloc.lower()


def _require_source(url: str, origin: tuple[str, str]):
    if _origin(url) != origin:
        raise UpdateError("版本信息未从预期来源返回。")


def _request(url: str, headers: dict[str, str], *, timeout: int = TIMEOUT,
             attempts: int = 2):
    headers = {"User-Agent": "InvoiceAudit-Updater/1", "Accept-Encoding": "identity", **headers}
    for attempt in range(1, attempts + 1):
        try:
            response = urlopen(Request(url, headers=headers), timeout=timeout)
        except HTTPError as error:
            if attempt == attempts or error.code not in {408, 502, 503, 504}:
                raise
            error.close()
        except (TimeoutError, URLError):
            if attempt == attempts:
                raise
        else:
            if urlparse(response.geturl()).scheme != "https":
                response.close()
                raise UpdateError("更新服务的响应使用了非 HTTPS 地址。")
            return response
        time.sleep(0.5)
    raise UpdateError("更新服务暂时不可用。")


def _github_json(url: str, origin: tuple[str, str], *, timeout: int = TIMEOUT,
                 attempts: int = 2):
    with _request(url, {"Accept": "application/vnd.github+json"},
                  timeout=timeout, attempts=attempts) as response:
        _require_source(response.geturl(), origin)
        return json.load(response)


def _retryable_http(error: HTTPError) -> bool:
    return error.code in {403, 408, 425, 429} or 500 <= error.code < 600


def _failure_reason(error: BaseException) -> str:
    if isinstance(error, HTTPError):
        return f"HTTP {error.code}"
    if isinstance(error, TimeoutError):
        return "连接或读取超时"
    if isinstance(error, URLError):
        reason = error.reason
        return "连接超时" if isinstance(reason, TimeoutError) else f"连接失败：{reason}"
    if isinstance(error, (ConnectionError, HTTPException, EOFError)):
        return "连接中断"
    return error.__class__.__name__


def _api_routes(repo: str):
    official = f"{OFFICIAL_API}/repos/{repo}/releases"
    return (("直连", official, _origin(OFFICIAL_API)),
            ("加速器", ACCELERATOR + official, _origin(ACCELERATOR)))


def _check_route(base: str, origin: tuple[str, str], repo: str,
                 current: tuple[int, int, int]) -> Release | None:
    def fetch(suffix: str):
        return _github_json(base + suffix, origin, timeout=API_TIMEOUT, attempts=1)

    try:
        data = fetch("/latest")
    except HTTPError as error:
        if error.code != 404:
            raise
        _require_source(error.geturl(), origin)
        error.close()
        try:
            listing = fetch("?per_page=1")
        except HTTPError as probe:
            if probe.code != 404:
                raise
            _require_source(probe.geturl(), origin)
            probe.close()
            raise UpdateError(f"GitHub 仓库不存在或无法公开访问：{repo}") from None
        if not isinstance(listing, list) or not all(isinstance(item, dict) for item in listing):
            raise UpdateError("GitHub 发行版列表格式无效。")
        return None
    tag = data["tag_name"]
    if data["draft"] or data["prerelease"] or _version(tag) <= current:
        return None
    asset = next((a for a in data["assets"]
                  if a["name"] == ASSET_NAME and a["state"] == "uploaded"), None)
    if asset is None:
        raise UpdateError(f"{tag} 缺少已发布的 {ASSET_NAME} 安装包。")
    digest = re.fullmatch(r"sha256:([\da-f]{64})", asset.get("digest") or "", re.ASCII)
    size = asset["size"]
    url = asset["browser_download_url"]
    expected_url = f"https://github.com/{repo}/releases/download/{tag}/{ASSET_NAME}"
    if url != expected_url or type(size) is not int or size < 1 or not digest:
        raise UpdateError("GitHub 安装包地址、大小或 SHA-256 校验信息无效。")
    return Release(tag.removeprefix("v"), tag, url, size, digest[1])


def check_update(repo: str, current_version: str) -> Release | None:
    """Return the newest stable release if its official installer is newer.

    Each route is tried once, direct first. Only access failures fall back to
    the accelerator; invalid metadata is reported without retrying.
    """
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII):
        raise UpdateError("GitHub 仓库名称无效。")
    current = _version(current_version)
    failures = []
    try:
        for label, base, origin in _api_routes(repo):
            try:
                return _check_route(base, origin, repo, current)
            except HTTPError as error:
                _require_source(error.geturl(), origin)
                if not _retryable_http(error):
                    raise
                failures.append((label, _failure_reason(error)))
                error.close()
            except (OSError, HTTPException, EOFError) as error:
                failures.append((label, _failure_reason(error)))
        details = "；".join(f"{label}：{reason}" for label, reason in failures)
        raise UpdateError(f"无法获取 GitHub 版本信息（{details}）。")
    except (OSError, HTTPException, URLError, ValueError, KeyError, TypeError) as error:
        raise UpdateError(f"读取 GitHub 版本信息失败：{error}") from error


class _RangeIgnored(Exception):
    pass


def _copy_response(response, output, length: int, advance: Callable[[int], None]):
    encoding = response.headers.get("Content-Encoding", "identity").lower()
    supplied_length = response.headers.get("Content-Length")
    if encoding != "identity" or (supplied_length is not None and supplied_length != str(length)):
        raise UpdateError("更新文件响应的大小或编码与预期不一致。")
    remaining = length
    while remaining:
        block = response.read(min(remaining, BUFFER_SIZE))
        if not block:
            raise UpdateError("更新文件下载中断，请重试。")
        output.write(block)
        remaining -= len(block)
        advance(len(block))
    if response.read(1):
        raise UpdateError("更新文件响应超出预期大小。")


def _download(url: str, path: Path, size: int, progress: Progress | None):
    count = min(WORKERS, max(1, (size + MIN_SEGMENT - 1) // MIN_SEGMENT))
    ranges = [(i * size // count, (i + 1) * size // count - 1) for i in range(count)]
    lock = threading.Lock()
    received = 0

    def advance(chunk: int):
        nonlocal received
        with lock:
            received += chunk
            if progress:
                progress(received, size)

    def slice_to_disk(response, first: int, last: int):
        if response.status == 200:
            raise _RangeIgnored()
        if (response.status != 206 or
                response.headers.get("Content-Range") != f"bytes {first}-{last}/{size}"):
            raise UpdateError("加速器返回了错误的分段范围。")
        with path.open("r+b") as output:
            output.seek(first)
            _copy_response(response, output, last - first + 1, advance)

    def fetch_part(first: int, last: int):
        with _request(url, {"Range": f"bytes={first}-{last}"}) as response:
            slice_to_disk(response, first, last)

    def full_download(response):
        if response.status != 200:
            raise UpdateError("加速器无法返回完整安装包。")
        with path.open("wb") as output:
            _copy_response(response, output, size, advance)

    first, last = ranges[0]
    try:
        with _request(url, {"Range": f"bytes={first}-{last}"}) as response:
            if response.status == 200:
                full_download(response)
                return
            with path.open("wb") as output:
                output.truncate(size)
            with ThreadPoolExecutor(max_workers=WORKERS - 1) as pool:
                futures = [pool.submit(fetch_part, start, end) for start, end in ranges[1:]]
                slice_to_disk(response, first, last)
                for future in futures:
                    future.result()
    except _RangeIgnored:
        # A proxy might ignore Range on only some requests. No worker is
        # writing now; discard every partial byte before the whole-file retry.
        received = 0
        if progress:
            progress(0, size)
        with _request(url, {}) as response:
            full_download(response)


def _verify_file(release: Release, path: Path):
    if path.stat().st_size != release.size:
        raise UpdateError("安装包文件大小校验失败。")
    with path.open("rb") as source:
        observed = hashlib.file_digest(source, "sha256").hexdigest()
    if observed != release.sha256:
        raise UpdateError("安装包 SHA-256 与 GitHub 发布记录不符，已停止更新。")


def download_update(release: Release, folder: str | Path, progress: Progress | None = None) -> Path:
    """Fetch from HubProxy, publishing the staged installer only after SHA-256 matches."""
    _version(release.version)
    directory = Path(folder).resolve() / release.version
    try:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / ASSET_NAME
        if target.is_file():
            try:
                _verify_file(release, target)
            except UpdateError:
                pass
            else:
                if progress:
                    progress(release.size, release.size)
                return target
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            staging = Path(tmp) / "installer.partial"
            _download(ACCELERATOR + release.url, staging, release.size, progress)
            _verify_file(release, staging)
            os.replace(staging, target)
        return target
    except (OSError, HTTPException, URLError, ValueError, EOFError) as error:
        raise UpdateError(f"下载安装包失败：{error}") from error


def _signed_metadata(path: Path) -> tuple[str, str]:
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = (
        "$ErrorActionPreference='Stop'; "
        "$s=Get-AuthenticodeSignature -LiteralPath $env:INVOICE_SIGNATURE_FILE; "
        "if ($s.Status -ne 'Valid' -or $s.SignatureType -ne 'Authenticode' "
        "-or -not $s.SignerCertificate) {exit 2}; "
        "$h=[Security.Cryptography.SHA256]::Create(); "
        "[BitConverter]::ToString($h.ComputeHash($s.SignerCertificate.RawData)).Replace('-',''); "
        "(Get-Item -LiteralPath $env:INVOICE_SIGNATURE_FILE).VersionInfo.ProductVersion"
    )
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
        env={**os.environ, "INVOICE_SIGNATURE_FILE": str(path),
             "PSModulePath": str(powershell.parent / "Modules")},
        capture_output=True,
        timeout=45, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    lines = result.stdout.decode("ascii", "replace").splitlines()
    if result.returncode or len(lines) != 2 or not re.fullmatch(r"[A-Fa-f0-9]{64}", lines[0]):
        raise UpdateError(f"{path.name} 的 Windows 代码签名验证失败。")
    return lines[0].lower(), lines[1].strip()


@contextmanager
def _read_only_installer(path: Path):
    """Prevent writes and replacement between verification and CreateProcess."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    close_file = kernel.CloseHandle
    close_file.argtypes = [wintypes.HANDLE]
    close_file.restype = wintypes.BOOL
    # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL
    handle = open_file(str(path), 0x80000000, 1, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        close_file(handle)


def apply_update(release: Release, path: str | Path):
    """Launch the installer after checking the official digest and Authenticode publisher."""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        raise UpdateError("请在已签名的 Windows 桌面版本中安装更新。")
    installer = Path(path).resolve()
    if installer.name != ASSET_NAME:
        raise UpdateError("安装包文件名无效。")
    try:
        with _read_only_installer(installer):
            _verify_file(release, installer)
            trusted, _ = _signed_metadata(Path(sys.executable).resolve())
            signer, version = _signed_metadata(installer)
            if signer != trusted:
                raise UpdateError("安装包签名与当前应用的发布证书不一致。")
            if version != release.version:
                raise UpdateError("安装包内的产品版本与 GitHub 发布版本不一致。")
            subprocess.Popen([str(installer)], cwd=installer.parent)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise UpdateError(f"无法验证或启动安装包：{error}") from error
