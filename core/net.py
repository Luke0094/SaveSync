"""
SaveSync - Shared HTTPS opener with certificate-store fallback.

Some Windows installations carry an outdated copy of a root/intermediate CA
in the system store and reject a site's perfectly fresh certificate chain
with "certificate has expired" (observed with api.vndb.org and
en.wikipedia.org on the new Let's Encrypt hierarchy, while browsers — which
ship their own trust stores — load the same sites fine).

open_url() tries the preferred SSL context first and, on a certificate
VERIFICATION failure only, retries once with the alternative store
(OS default ⇄ bundled certifi). Whichever store succeeds is promoted to
preferred for the rest of the process, so affected hosts don't pay a failed
handshake on every call. Verification itself is never disabled.
"""
import http.client
import logging
import ssl
import threading
import time
from collections import OrderedDict
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

_IMAGE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def image_fetch_request(url: str) -> tuple[urllib.request.Request, str]:
    """Build a Request for fetching a candidate/cover image with the
    headers real-world hosts actually require, plus the URL it actually
    points at (the /thumb/ rewrite below can change it — callers that
    cache by URL need the same string the bytes actually came from).

    A bare, header-less request 403s or silently serves a placeholder on
    many forum attachment CDNs, which require the parent site as Referer
    (attachments.example.com -> example.com); those hosts also often force
    a tiny thumbnail at a /thumb/ path even when the full attachment sits
    one path segment away. Used by both the confirmed-download path (which
    had this logic) and the candidate-preview thumbnail fetch (which
    didn't — a plain request there silently failed on exactly these hosts,
    so the preview stayed blank even though confirming and downloading for
    real, through the header-aware path, worked)."""
    parts = urllib.parse.urlsplit(url)
    referer = f"{parts.scheme}://{parts.netloc}/"
    host = (parts.netloc or "").lower()
    if host.startswith("attachments."):
        origin = host.split(".", 1)[-1]
        referer = f"https://{origin}/"
    if "/thumb/" in (parts.path or ""):
        url = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc,
             (parts.path or "").replace("/thumb/", "/", 1),
             parts.query, parts.fragment)
        )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _IMAGE_UA,
            "Accept": "image/jpeg,image/png,image/webp,image/*,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": referer,
        },
    )
    return req, url

_lock = threading.Lock()
# None = OS default trust store; an SSLContext = the certifi-backed store.
_preferred_ctx: ssl.SSLContext | None = None
_certifi_ctx: ssl.SSLContext | None = None
_certifi_unavailable = False


def _get_certifi_context() -> ssl.SSLContext | None:
    """Build (once) an SSLContext anchored on certifi's CA bundle."""
    global _certifi_ctx, _certifi_unavailable
    if _certifi_ctx is not None or _certifi_unavailable:
        return _certifi_ctx
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception as e:          # certifi missing or unreadable bundle
        logger.debug(f"certifi CA bundle unavailable: {e}")
        _certifi_unavailable = True
        return None
    with _lock:
        if _certifi_ctx is None:
            _certifi_ctx = ctx
    return _certifi_ctx


def _is_cert_verify_error(exc: Exception) -> bool:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, ssl.SSLCertVerificationError)


# The most a page, an API answer or a picture may be. The addresses come off search results and scraped pages, and a
# body read whole with no limit is a memory exhaustion one link away. Pictures have their own, lower cap (fetch_image).
MAX_RESPONSE_BYTES = 20 * 1024 * 1024


def _not_public(url: str) -> str:
    """Why *url* must not be fetched - a host that is this computer or the local network - or "". The addresses come
    from search results and the pages they lead to: one of them (or a redirect) pointing at 127.0.0.1, the router or
    a NAS would have SaveSync send requests into the user's own network. A name that cannot be resolved here is let
    through (a proxy may resolve it; nothing is known to be wrong with it)."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url)
    except ValueError:
        return "an address that cannot be read"
    if parts.scheme.lower() not in ("http", "https"):
        return f"not a web address ({parts.scheme or 'none'})"
    host = (parts.hostname or "").strip("[]")
    if not host:
        return "no host"
    name = host.lower().rstrip(".")          # ("localhost." is localhost too)
    if name in ("localhost", "localhost.localdomain") or name.endswith(".localhost"):
        return "this computer"
    legacy = _legacy_ipv4(host)
    try:
        addrs = [legacy or ipaddress.ip_address(host)]
    except ValueError:
        # A name: looked up here only when no proxy is set - behind one, the proxy resolves it (and a fake-IP proxy
        # answers 198.18.x.x for every name, which says nothing about where the request really goes).
        if urllib.request.getproxies():
            return ""
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return ""
        addrs = []
        for info in infos:
            try:
                addrs.append(ipaddress.ip_address(info[4][0].split("%", 1)[0]))
            except ValueError:
                pass
    for a in addrs:
        if _local_address(a):
            return f"a local or reserved address ({a})"
    return ""


def _legacy_ipv4(host: str):
    """*host* when it is an IPv4 address in one of the old forms browsers still read as one - 127.1, 2130706433,
    0x7f000001, 0177.0.0.1, 0 (fewer than four parts, hexadecimal, octal) - as that address; else None. Not a name to
    look up: a resolver may refuse them (Windows does) and so let them through, while a browser opens 127.0.0.1."""
    import ipaddress
    parts = host.split(".")
    if parts and parts[-1] == "":
        parts.pop()                          # (a final dot)
    if not 1 <= len(parts) <= 4:
        return None
    nums = []
    for part in parts:
        low = part.lower()
        try:
            if low.startswith("0x"):
                nums.append(int(low[2:] or "0", 16))
            elif len(low) > 1 and low.startswith("0"):
                nums.append(int(low, 8))
            else:
                nums.append(int(low, 10))
        except ValueError:
            return None                      # (a part that is no number: a name)
    *head, last = nums
    if any(n > 255 for n in head) or last >= 256 ** (5 - len(nums)):
        return None
    value = last
    for i, n in enumerate(head):
        value += n << (8 * (3 - i))
    return ipaddress.IPv4Address(value)


def _local_address(a) -> bool:
    """This computer or the local network, by name of network - an explicit list, not ``not is_global``: that also
    takes in 198.18.0.0/15 (where fake-IP DNS proxies put every name) and the carrier-grade NAT range, and the
    scraping of whoever uses one would come back empty without a word."""
    import ipaddress
    if getattr(a, "ipv4_mapped", None) is not None:
        a = a.ipv4_mapped
    if a.is_loopback or a.is_link_local or a.is_unspecified or a.is_multicast:
        return True
    if a.version == 4:
        return any(a in ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "0.0.0.0/8"))
    return a in ipaddress.ip_network("fc00::/7")


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to a public web address (see _not_public)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        why = _not_public(newurl)
        if why:
            raise urllib.error.HTTPError(newurl, code, f"redirect refused: {why}", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _CappedResponse:
    """The response, read no further than MAX_RESPONSE_BYTES: past it read() raises instead of filling memory."""

    def __init__(self, resp, cap: int = MAX_RESPONSE_BYTES):
        self._resp = resp
        self._cap = cap
        self._got = 0

    def read(self, amt=None):
        if amt is None or amt < 0:
            data = self._resp.read(self._cap - self._got + 1)
        else:
            data = self._resp.read(amt)
        self._got += len(data)
        if self._got > self._cap:
            self._resp.close()
            raise ValueError(f"response larger than {self._cap // (1024 * 1024)} MB - not read")
        return data

    def __getattr__(self, name):
        return getattr(self._resp, name)

    def __iter__(self):                  # (line by line, as the response itself: within the same cap)
        while True:
            line = self._resp.readline(self._cap - self._got + 1)
            if not line:
                return
            self._got += len(line)
            if self._got > self._cap:
                self._resp.close()
                raise ValueError(f"response larger than {self._cap // (1024 * 1024)} MB - not read")
            yield line

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._resp.close()
        return False


def _connect_public(address, *args, **kwargs):
    """socket.create_connection - refused when the address it reached is this computer or the local network. The name
    is looked up again to connect (_not_public looked it up once already), and it may answer something else the second
    time (DNS rebinding): what counts is where the connection went. Checked before a byte of the request is sent."""
    import ipaddress
    import socket
    sock = socket.create_connection(address, *args, **kwargs)
    try:
        peer = ipaddress.ip_address(str(sock.getpeername()[0]).split("%", 1)[0])
    except (OSError, ValueError):
        sock.close()
        raise OSError("not fetched: the address connected to could not be read")
    if _local_address(peer):
        sock.close()
        raise OSError(f"not fetched: a local or reserved address ({peer})")
    return sock


class _PublicHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PublicHTTPConnection, req)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req, context=self._context)


def _urlopen(url_or_req, timeout, context):
    url = url_or_req.full_url if isinstance(url_or_req, urllib.request.Request) else str(url_or_req)
    why = _not_public(url)
    if why:
        raise urllib.error.URLError(f"not fetched: {why}")
    # Direct, the address actually connected to is checked too (_connect_public). Behind a proxy the connection is
    # the proxy's - often on this computer - and the proxy resolves the names: as _not_public, not checked there.
    direct = not urllib.request.getproxies()
    https_handler = _PublicHTTPSHandler if direct else urllib.request.HTTPSHandler
    https = https_handler(context=context) if context is not None else https_handler()
    handlers = [_PublicRedirectHandler(), https]
    if direct:
        handlers.append(_PublicHTTPHandler())
    opener = urllib.request.build_opener(*handlers)
    return _CappedResponse(opener.open(url_or_req, timeout=timeout))


def open_url(url_or_req, timeout: float = 10):
    """urllib.request.urlopen with automatic trust-store fallback - for public web addresses only (a host on this
    computer or the local network is refused, also when a redirect leads there: _not_public) and with the body
    read no further than MAX_RESPONSE_BYTES.

    Raises exactly what urlopen raises; the fallback only engages on
    certificate-verification failures and never weakens verification.
    """
    global _preferred_ctx
    preferred = _preferred_ctx
    try:
        return _urlopen(url_or_req, timeout, preferred)
    except (urllib.error.URLError, ssl.SSLCertVerificationError) as e:
        if not _is_cert_verify_error(e):
            raise
        # Alternative store: certifi when the OS store failed, and vice versa
        alt = _get_certifi_context() if preferred is None else None
        if alt is preferred:        # no certifi available → nothing to try
            raise
        resp = _urlopen(url_or_req, timeout, alt)
        with _lock:
            _preferred_ctx = alt
        which = "bundled certifi CA store" if alt is not None else "OS trust store"  # i18n-ignore (log text)
        logger.info(
            f"Certificate store rejected a valid-looking chain — switched to {which} "
            f"for subsequent HTTPS requests ({e})"
        )
        return resp


# ── Pictures already downloaded this session ────────────────────────────────
#
# A game's picture used to be fetched once for the candidate preview, once more
# for the chip dialog's thumbnail and once more when Apply saved it — and the
# preview dialog is rebuilt on every Back, so even the first was repeated. The
# bytes of a picture that has arrived whole are kept here, in memory, and the
# next place that wants the same URL is handed them. Nothing is written to disk
# from here: what gets SAVED is still decided (and re-encoded) by the dialog.
#
# Only what is safe to save is admitted: a complete body, within the size cap,
# that starts like an image. A truncated read or an error page served with a 200
# must never be handed to a caller that would write it down as the cover.

IMAGE_FETCH_LIMIT = 16 * 1024 * 1024          # a single picture, bytes
_IMAGE_CACHE_BUDGET = 64 * 1024 * 1024        # all of them together
_image_cache: "OrderedDict[str, bytes]" = OrderedDict()
_image_cache_bytes = 0
_image_cache_lock = threading.Lock()


def looks_like_image(data: bytes) -> bool:
    """True when *data* starts with the signature of a picture format."""
    if not data or len(data) < 12:
        return False
    head = data[:16]
    return (head[:3] == b"\xff\xd8\xff"                       # JPEG
            or head[:8] == b"\x89PNG\r\n\x1a\n"               # PNG
            or head[:6] in (b"GIF87a", b"GIF89a")
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
            or head[:2] == b"BM"                              # BMP
            or head[:4] == b"\x00\x00\x01\x00"                # ICO
            or (head[4:8] == b"ftyp" and b"avi" in data[8:16]))   # AVIF


def _image_key(url: str) -> str:
    url = (url or "").strip()
    return "https:" + url if url.startswith("//") else url


def cached_image(url: str):
    """``(url the bytes came from, bytes)`` for a picture already downloaded
    this session, or None. Found by the URL as asked for and by the URL the
    request is really made to (the /thumb/ rewrite of image_fetch_request)."""
    url = _image_key(url)
    if not url.startswith("http"):
        return None
    keys = [url]
    try:
        resolved = image_fetch_request(url)[1]
        if resolved != url:
            keys.insert(0, resolved)
    except Exception:
        pass
    with _image_cache_lock:
        for k in keys:
            data = _image_cache.get(k)
            if data is not None:
                _image_cache.move_to_end(k)
                return k, data
    return None


def remember_image(url: str, resolved_url: str, data: bytes) -> bool:
    """Keep a picture that arrived whole. Filed under the URL it was asked for
    AND the one it came from; False (nothing kept) when it is not safe to save
    as is — too big, or not an image."""
    global _image_cache_bytes
    if not data or len(data) > IMAGE_FETCH_LIMIT or not looks_like_image(data):
        return False
    with _image_cache_lock:
        for k in dict.fromkeys((_image_key(resolved_url), _image_key(url))):
            if not k:
                continue
            old = _image_cache.pop(k, None)
            if old is not None:
                _image_cache_bytes -= len(old)
            _image_cache[k] = data
            _image_cache_bytes += len(data)
        while _image_cache_bytes > _IMAGE_CACHE_BUDGET and _image_cache:
            _k, dropped = _image_cache.popitem(last=False)
            _image_cache_bytes -= len(dropped)
    return True


def fetch_image(url: str, timeout: float = 20, total_timeout: float = 90):
    """``(url fetched, bytes)`` for a picture — from the session's store when it
    is there, from the network otherwise (and then kept). None when it cannot
    be had or the host did not answer with a picture. Safe on a worker thread.

    *timeout* is the wait for each reply from the host; *total_timeout* bounds the
    whole picture, so a host that keeps sending a few bytes at a time cannot hold
    the caller for as long as it likes."""
    hit = cached_image(url)
    if hit is not None:
        return hit
    url = _image_key(url)
    if not url.startswith("http"):
        return None
    try:
        req, resolved = image_fetch_request(url)
        deadline = time.monotonic() + total_timeout
        with open_url(req, timeout=timeout) as response:
            ct = response.headers.get("Content-Type", "")
            if ct and not ct.startswith("image/") and "octet-stream" not in ct:
                logger.warning(f"Not an image: Content-Type {ct!r} for {resolved!r}")
                return None
            chunks, size = [], 0
            # read1: hands back what has arrived, where read(n) waits for all n
            # bytes — and with it the deadline below would never get a look in.
            read_some = getattr(response, "read1", response.read)
            while size <= IMAGE_FETCH_LIMIT:
                chunk = read_some(min(65536, IMAGE_FETCH_LIMIT + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if time.monotonic() > deadline:
                    raise TimeoutError(f"more than {total_timeout:.0f}s for {resolved!r}")
            data = b"".join(chunks)
    except Exception as e:
        logger.error(f"Failed to download image: {e}")
        return None
    if len(data) > IMAGE_FETCH_LIMIT:
        logger.warning(f"Picture over {IMAGE_FETCH_LIMIT // (1024 * 1024)} MB not used: {resolved!r}")
        return None
    logger.info(f"Downloaded {len(data)}B, Content-Type: {ct!r}")
    remember_image(url, resolved, data)
    return resolved, data
