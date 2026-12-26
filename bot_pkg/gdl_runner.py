"""gallery-dl subprocess launcher with transparent Chrome TLS impersonation.

Upstream gallery-dl uses Python's `requests`/`urllib3` (OpenSSL TLS stack),
which DDoS-Guard and Cloudflare fingerprint and block with 403 even when valid
cookies are supplied.

Invoking `python -m bot_pkg.gdl_runner <gallery-dl args...>` installs a
`requests.adapters.BaseAdapter` backed by `curl_cffi` (impersonate="chrome")
onto `requests.Session` BEFORE gallery-dl runs — giving gallery-dl real Chrome
JA3/JA4 + HTTP/2 fingerprints while preserving 100% of gallery-dl's own
cookie jar, redirects, retries, headers, and streaming file downloads.

Falls back transparently to stock gallery-dl if `curl_cffi` is unavailable or
`AZBOT_GDL_CURL_CFFI=0`.
"""
import io
import os
import sys
from email.message import Message as _EmailMessage


def _install_curl_cffi_adapter():
    if os.environ.get("AZBOT_GDL_CURL_CFFI", "1").strip() in ("0", "false", "no"):
        return False
    try:
        from curl_cffi import requests as cffi_req
        import requests
        from requests.adapters import BaseAdapter
        from requests.cookies import extract_cookies_to_jar
        from requests.models import Response
        from requests.structures import CaseInsensitiveDict
    except Exception:
        return False

    impersonate_target = os.environ.get("AZBOT_GDL_IMPERSONATE", "chrome").strip() or "chrome"

    class _RawStream:
        """Minimal urllib3.HTTPResponse-compatible wrapper around a curl_cffi
        streaming response so requests/gallery-dl's iter_content, read, close,
        and cookie extraction all work seamlessly."""

        def __init__(self, cffi_resp, headers_list):
            self._resp = cffi_resp
            self._iter = cffi_resp.iter_content(chunk_size=65536)
            self._buf = bytearray()
            self._closed = False
            msg = _EmailMessage()
            for k, v in headers_list:
                try:
                    msg.add_header(str(k), str(v))
                except Exception:
                    pass
            # urllib3 / http.cookiejar look at raw._original_response.msg
            self._original_response = type("_OrigResp", (), {"msg": msg})()

        def read(self, amt=None, decode_content=True):
            if self._closed:
                return b""
            if amt is None or amt < 0:
                chunks = [bytes(self._buf)]
                self._buf.clear()
                for c in self._iter:
                    if c:
                        chunks.append(c)
                self.close()
                return b"".join(chunks)
            while len(self._buf) < amt:
                try:
                    c = next(self._iter)
                    if c:
                        self._buf.extend(c)
                except StopIteration:
                    break
            out = bytes(self._buf[:amt])
            del self._buf[:amt]
            return out

        def stream(self, amt=65536, decode_content=True):
            while True:
                data = self.read(amt, decode_content=decode_content)
                if not data:
                    break
                yield data

        def close(self):
            if not self._closed:
                self._closed = True
                try:
                    self._resp.close()
                except Exception:
                    pass

        def release_conn(self):
            self.close()

    class CurlCffiAdapter(BaseAdapter):
        def __init__(self):
            super().__init__()
            self._cffi = cffi_req.Session(impersonate=impersonate_target)

        def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
            hdrs = {}
            for k, v in (request.headers or {}).items():
                # Let curl_cffi manage Host / Content-Length / Accept-Encoding cleanly
                if k.lower() in ("host", "content-length"):
                    continue
                hdrs[k] = v

            cffi_proxies = None
            if proxies:
                cffi_proxies = dict(proxies)

            cffi_timeout = timeout
            if isinstance(timeout, tuple) and len(timeout) == 2:
                # curl_cffi accepts float or (connect, read) tuple
                cffi_timeout = timeout

            try:
                cr = self._cffi.request(
                    method=request.method,
                    url=request.url,
                    headers=hdrs,
                    data=request.body,
                    proxies=cffi_proxies,
                    timeout=cffi_timeout,
                    verify=bool(verify),
                    allow_redirects=False,  # requests.Session owns redirects + cookiejar!
                    stream=stream,
                )
            except Exception as e:
                raise requests.exceptions.RequestException(str(e), request=request) from e

            resp = Response()
            resp.status_code = int(cr.status_code)
            resp.reason = getattr(cr, "reason", "") or ""
            resp.url = str(getattr(cr, "url", request.url) or request.url)
            resp.request = request
            resp.connection = self

            # Extract multi-value headers (critical for multiple Set-Cookie headers!)
            raw_hdrs = []
            try:
                if hasattr(cr.headers, "multi_items"):
                    raw_hdrs = list(cr.headers.multi_items())
                elif hasattr(cr.headers, "items"):
                    raw_hdrs = list(cr.headers.items())
            except Exception:
                pass

            resp.headers = CaseInsensitiveDict()
            for k, v in raw_hdrs:
                kl = str(k)
                if kl in resp.headers:
                    resp.headers[kl] = f"{resp.headers[kl]}, {v}"
                else:
                    resp.headers[kl] = str(v)

            if stream:
                resp.raw = _RawStream(cr, raw_hdrs)
            else:
                body = cr.content or b""
                resp._content = body
                resp._content_consumed = True
                raw_bio = io.BytesIO(body)
                msg = _EmailMessage()
                for k, v in raw_hdrs:
                    try:
                        msg.add_header(str(k), str(v))
                    except Exception:
                        pass
                raw_bio._original_response = type("_OrigResp", (), {"msg": msg})()
                raw_bio.release_conn = lambda: None
                resp.raw = raw_bio
                try:
                    cr.close()
                except Exception:
                    pass

            resp.encoding = requests.utils.get_encoding_from_headers(resp.headers)
            try:
                extract_cookies_to_jar(resp.cookies, request, resp.raw)
            except Exception:
                pass
            return resp

        def close(self):
            try:
                self._cffi.close()
            except Exception:
                pass

    orig_init = requests.Session.__init__

    def _patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        adapter = CurlCffiAdapter()
        self.mount("https://", adapter)
        self.mount("http://", adapter)

    requests.Session.__init__ = _patched_init
    return True


def main():
    _install_curl_cffi_adapter()
    import gallery_dl
    sys.exit(gallery_dl.main())


if __name__ == "__main__":
    main()
