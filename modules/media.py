# -*- coding: utf-8 -*-
import base64
import ipaddress
import requests
import socket
from urllib.parse import urljoin
from urllib.parse import urlsplit
from modules.qq.faces import is_face_attachment

# ============================================================
# 7A. QQ 图片附件 -> DeepSeek Vision（图片不写入共享记忆）
# ============================================================
# 不改变 .env；仅当前请求持有图片字节，JSON 里始终只保存文字占位。
# 最多 3 张、每张 8 MiB，保证 base64 请求体远低于 DeepSeek 48 MiB 限制。
IMAGE_MAX_COUNT = 3
IMAGE_MAX_BYTES = 8 * 1024 * 1024
IMAGE_REDIRECT_LIMIT = 2
IMAGE_TIMEOUT = (6, 20)
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp")


def _attachment_field(attachment, key, default=None):
    if isinstance(attachment, dict):
        return attachment.get(key, default)
    return getattr(attachment, key, default)


def extract_image_urls(message):
    """兼容 botpy 的 dict / 对象附件；只选择图片，不把其他文件发往模型。"""
    found = []
    for item in getattr(message, "attachments", None) or []:
        if is_face_attachment(item):
            continue
        url = _attachment_field(item, "url", "")
        mime = str(_attachment_field(item, "content_type", "") or "").lower()
        name = str(_attachment_field(item, "filename", "") or "").lower()
        file_type = _attachment_field(item, "file_type", None)
        if not isinstance(url, str) or not url.strip():
            continue
        clean_url = url.strip()
        try:
            candidate_path = urlsplit(clean_url if not clean_url.startswith("//") else "https:" + clean_url).path.lower()
        except ValueError:
            continue
        is_image = (
            mime.startswith("image/")
            or name.endswith(_IMAGE_SUFFIXES)
            or candidate_path.endswith(_IMAGE_SUFFIXES)
            or str(file_type) == "1"
        )
        if is_image and clean_url not in found:
            found.append(clean_url)
    return found


def _validate_public_image_url(url):
    """阻止私网/本机访问，限制 QQ 附件的 HTTP(S) 地址。"""
    if url.startswith("//"):
        url = "https:" + url
    if not isinstance(url, str) or len(url) > 8192:
        raise ValueError("图片地址无效或过长")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
    except ValueError as exc:
        raise ValueError("图片 URL 格式不合法") from exc
    if (parsed.scheme not in ("http", "https") or not hostname
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("图片地址必须为合法的 HTTP(S) 地址")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("图片端口无效") from exc
    if port is not None and port not in (80, 443):
        raise ValueError("不允许从非标准端口下载图片")
    host = parsed.hostname
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        raise ValueError("拒绝访问本机图片地址")
    # 拒绝字面 IP，避免 127/8、RFC1918、IPv6 local、云元数据 IP 等访问。
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("图片地址不能直接使用 IP")
    try:
        addresses = socket.getaddrinfo(host, port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError("图片域名解析失败") from exc
    if not addresses:
        raise ValueError("无法解析图片地址")
    for item in addresses:
        ip = ipaddress.ip_address(item[4][0])
        if not ip.is_global:
            raise ValueError("图片域名解析到了非公网地址")
    return url


def _detect_image_mime(data):
    """使用文件头识别真正的图片格式，不相信 URL 后缀或 MIME 声明。"""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("附件不是受支持的图片（JPEG/PNG/GIF/WebP）")


def download_qq_images_as_data_urls(urls):
    """同步下载（由 asyncio.to_thread 调用）；限时限量且不保存到硬盘。"""
    if not urls:
        return []
    if len(urls) > IMAGE_MAX_COUNT:
        raise ValueError("一次最多支持 {} 张图片".format(IMAGE_MAX_COUNT))
    output = []
    for raw_url in urls:
        url = raw_url
        for redirect_count in range(IMAGE_REDIRECT_LIMIT + 1):
            url = _validate_public_image_url(url)
            try:
                # 代理配置沿用 requests 的默认环境变量行为。
                with requests.get(url, stream=True, timeout=IMAGE_TIMEOUT, allow_redirects=False) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        if redirect_count >= IMAGE_REDIRECT_LIMIT:
                            raise ValueError("图片地址重定向次数过多")
                        location = response.headers.get("Location", "")
                        if not location:
                            raise ValueError("图片地址重定向缺少目标")
                        url = urljoin(url, location)
                        continue
                    response.raise_for_status()
                    size_header = response.headers.get("Content-Length", "")
                    if size_header.isdigit() and int(size_header) > IMAGE_MAX_BYTES:
                        raise ValueError("单张图片超过 8 MiB 限制")
                    buf = bytearray()
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        if len(buf) + len(chunk) > IMAGE_MAX_BYTES:
                            raise ValueError("单张图片超过 8 MiB 限制")
                        buf.extend(chunk)
                    mime = _detect_image_mime(buf)
                    output.append("data:{};base64,{}".format(mime, base64.b64encode(buf).decode("ascii")))
                    break
            except requests.exceptions.RequestException as exc:
                raise RuntimeError("图片下载失败：{}".format(type(exc).__name__)) from exc
    return output


def _image_text_marker(count):
    return "[发送了一张图片]" if count == 1 else "[发送了{}张图片]".format(count)

