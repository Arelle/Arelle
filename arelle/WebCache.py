"""
See COPYRIGHT.md for copyright information.

For SEC EDGAR data access see: https://www.sec.gov/os/accessing-edgar-data
e.g., User-Agent: Sample Company Name AdminContact@<sample company domain>.com

"""
from __future__ import annotations

import calendar
import contextlib
import io
import json
import logging
import os
import posixpath
import shutil
import sys
import time
import zlib
from collections.abc import Callable
from email.utils import parsedate as email_parsedate
from http.client import IncompleteRead
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Self
from urllib import request as proxyhandlers
from urllib.error import ContentTooShortError, HTTPError, URLError
from urllib.parse import quote, unquote, urlparse, urlsplit, urlunsplit

import regex as re

try:
    import ssl
except ImportError:
    ssl = None  # type: ignore[assignment]

from arelle import Version
from arelle.FileSource import SERVER_WEB_CACHE, archiveFilenameParts
from arelle.PythonUtil import isLegacyAbs
from arelle.typing import TypeGetText
from arelle.UrlUtil import isHttpUrl

if TYPE_CHECKING:
    from arelle.Cntlr import Cntlr

_: TypeGetText

addServerWebCache = None

DIRECTORY_INDEX_FILE = "!~DirectoryIndex~!"
FILE_LOCK_TIMEOUT = 30
INF = float("inf")
RETRIEVAL_RETRY_COUNT = 5
# HTTP status codes of server conditions that a repeated request may not meet: a request timed out, too many
# requests, and server errors such as 503 Service Unavailable, which a busy server returns during sustained
# retrieval of many files.
TRANSIENT_HTTP_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
TRANSIENT_RETRY_BASE_DELAY_SECONDS = 1.0
# Total wait for the retries of one download.  A download holds the cache file lock, and another process waiting
# on that lock gives up after FILE_LOCK_TIMEOUT, so the wait is kept well below it.  A wait that would exceed the
# budget is not shortened: retrying before the delay a server asked for risks its penalties, so the download fails.
TRANSIENT_RETRY_WAIT_BUDGET_SECONDS = 20.0


def getDefaultHttpUserAgent() -> str:
    return f"Mozilla/5.0 (Arelle/{Version.__version__}) Email/NotRegistered@arelle.org"


# The xbrl.org server accepts requests for both http and https as well as with or without the WWW subdomain.
# Don't require duplicating these files in the cache.
_XBRL_ORG_URL_PREFIXES = frozenset([
    "http://www.xbrl.org/",
    "http://xbrl.org/",
    "https://www.xbrl.org/",
    "https://xbrl.org/",
])
XBRL_ORG_CACHE_REDIRECTS = {
    prefix: _XBRL_ORG_URL_PREFIXES.difference({prefix})
    for prefix in _XBRL_ORG_URL_PREFIXES
}


class ProxyTuple(NamedTuple):
    useOsProxy: bool
    urlAddr: str | None = None
    urlPort: str | None = None
    user: str | None = None
    password: str | None = None

    @classmethod
    def coerce(cls, value: list[str | None] | Self | None) -> ProxyTuple | None:
        if value is None:
            return None
        if isinstance(value, cls):
            return value
        # Config persists proxy settings as JSON, so they come back as a 5-element list.
        if isinstance(value, (tuple, list)) and len(value) == 5:
            return cls(*value)
        return None

    @property
    def authority(self) -> str:
        parts = ""
        if self.user and self.password:
            parts += f"{self.user}:{self.password}@"
        if self.urlAddr:
            parts += self.urlAddr
        if self.urlPort:
            parts += f":{self.urlPort}"
        return parts


def proxyDirFmt(httpProxyTuple: ProxyTuple | None) -> dict[str, str] | None:
    if httpProxyTuple is None or httpProxyTuple.useOsProxy:
        # let ProxyHandler fall back to OS / environment proxy
        return None
    if not httpProxyTuple.urlAddr:
        # block use of any proxy
        return {}
    proxyUrl = f"http://{httpProxyTuple.authority}"
    return {"http": proxyUrl, "https": proxyUrl}


def proxyTuple(url: str) -> ProxyTuple: # system, none, or [scheme://][user[:password]@]host[:port]
    if url == "none":
        return ProxyTuple(useOsProxy=False)
    if url == "system":
        return ProxyTuple(useOsProxy=True)
    # urlparse needs a scheme to recognize user:password@host:port.
    if "://" not in url:
        url = "http://" + url
    parsed = urlparse(url)
    return ProxyTuple(
        useOsProxy=False,
        urlAddr=parsed.hostname,
        urlPort=str(parsed.port) if parsed.port else None,
        user=parsed.username,
        password=parsed.password,
    )


def lastModifiedTime(headers: dict[str, str]) -> float | None:
    if headers:
        headerTimeStamp = headers["last-modified"]
        if headerTimeStamp:
            hdrTime = email_parsedate(headerTimeStamp)
            if hdrTime:
                return time.mktime(hdrTime)
    return None


class WebCache:
    default_timeout: float | int | None = None

    def __init__(
        self, cntlr: Cntlr,
        httpProxyTuple: ProxyTuple | None
    ) -> None:

        self.cntlr = cntlr
        # WebCache is constructed inside Cntlr.__init__, so cntlr is a live object but its
        # attributes are only assigned as __init__ progresses. WebCache uses plugin hooks, so
        # cntlr.plugins must already be assigned.
        assert hasattr(cntlr, "plugins"), "cntlr.plugins must be assigned"
        self._timeout: float | int | None = None

        self._noCertificateCheck: bool = False
        self._httpUserAgent: str = getDefaultHttpUserAgent()
        self._httpsRedirect: bool = False
        self._redirectFallbackMap: dict[re.Pattern[str], str] = {}
        self._baseProxyHandlers: list[proxyhandlers.BaseHandler] = []
        self._opener: proxyhandlers.OpenerDirector | None = None
        self.resetProxies(httpProxyTuple)

        if cntlr.isGAE:
            self.cacheDir: str = SERVER_WEB_CACHE # GAE type servers
            self.encodeFileChars: re.Pattern[str] = re.compile(r"[:^]")
        elif sys.platform == "darwin" and "/Application Support/" in cntlr.userAppDir:
            self.cacheDir = cntlr.userAppDir.replace("Application Support","Caches")
            self.encodeFileChars = re.compile(r"[:^]")

        else:  #windows and unix
            self.cacheDir = cntlr.userAppDir + os.sep + "cache"
            if sys.platform.startswith("win"):
                self.encodeFileChars = re.compile(r'[<>:"\\|?*^]')
            else:
                self.encodeFileChars = re.compile(r"[:^]")
        self.builtInCacheDir: str = os.path.abspath(os.path.join(__file__, "..", "resources", "cache"))
        self.decodeFileChars: re.Pattern[str] = re.compile(r"\^[0-9]{3}")
        self.workOffline: bool = False
        self._logDownloads: bool = False
        self.maxAgeSeconds: float = 60.0 * 60.0 * 24.0 * 7.0 # seconds before checking again for file
        if cntlr.hasFileSystem and not cntlr.disablePersistentConfig:
            self.urlCheckJsonFile: str = cntlr.userAppDir + os.sep + "cachedUrlCheckTimes.json"
            try:
                with io.open(self.urlCheckJsonFile, "rt", encoding="utf-8") as f:
                    self.cachedUrlCheckTimes: dict[str, str] = json.load(f)
            except Exception:
                self.cachedUrlCheckTimes = {}
        else:
            self.cachedUrlCheckTimes = {}
        self.cachedUrlCheckTimesModified: bool = False
        self._normalizeUrlCache: dict[tuple[str | None, str | None], str | None] = {}

    @property
    def timeout(self) -> float | None:
        return self._timeout or WebCache.default_timeout

    @timeout.setter
    def timeout(self, seconds: float | int | None) -> None:
        self._timeout = seconds

    @property
    def recheck(self) -> str:
        days = self.maxAgeSeconds / (60.0 * 60.0 * 24.0)
        if days == INF:
            return "never"
        elif days >= 30:
            return "monthly"
        elif days >= 7:
            return "weekly"
        elif days >= 1:
            return "daily"
        elif self.maxAgeSeconds >= 3600.0:
            return "hourly"
        elif self.maxAgeSeconds >= 900.0: # 15 minutes. just intended for testing
            return "quarter-hourly"
        else:
            return "(invalid)"

    @recheck.setter
    def recheck(self, recheckInterval: str) -> None:
        self.maxAgeSeconds = {"daily": 1.0, "weekly": 7.0, "monthly": 30.0, "never": INF,
                              "hourly": 1.0/24.0, "quarter-hourly": 1.0/96.0 # lower numbers for testing purposes
                              }.get(recheckInterval, 7.0) * (60.0 * 60.0 * 24.0)

    @property
    def logDownloads(self) -> bool:
        return self._logDownloads

    @logDownloads.setter
    def logDownloads(self, _logDownloads: bool) -> None:
        self._logDownloads = _logDownloads

    def saveUrlCheckTimes(self) -> None:
        if self.cachedUrlCheckTimesModified and not self.cntlr.disablePersistentConfig:
            with io.open(self.urlCheckJsonFile, "wt", encoding="utf-8") as f:
                f.write(json.dumps(self.cachedUrlCheckTimes, ensure_ascii=False, indent=0))
            self.cachedUrlCheckTimesModified = False

    @property
    def noCertificateCheck(self) -> bool:
        return self._noCertificateCheck

    @noCertificateCheck.setter
    def noCertificateCheck(self, check: bool) -> None:
        priorValue = self._noCertificateCheck
        self._noCertificateCheck = check
        if priorValue != check:
            self.resetProxies(self._httpProxyTuple)

    @property
    def httpUserAgent(self) -> str:
        return self._httpUserAgent

    @httpUserAgent.setter
    def httpUserAgent(self, userAgent: str | None) -> None:
        if not userAgent: # None or blank sets to default
            userAgent = getDefaultHttpUserAgent()
        priorValue = self._httpUserAgent
        self._httpUserAgent = userAgent
        if priorValue != userAgent:
            self.resetProxies(self._httpProxyTuple)

    @property
    def httpsRedirect(self) -> bool:
        return self._httpsRedirect

    @httpsRedirect.setter
    def httpsRedirect(self, value: bool) -> None:
        self._httpsRedirect = value

    def redirectFallback(self, matchPattern: re.Pattern[str], replaceFormat: str) -> None:
        self._redirectFallbackMap[matchPattern] = replaceFormat

    def resetProxies(self, httpProxyTuple: ProxyTuple | None) -> None:
        # for ntlm user and password are required
        self.hasNTLM = False
        # save for resetting in noCertificateCheck setter
        self._httpProxyTuple = httpProxyTuple
        if httpProxyTuple is not None and httpProxyTuple.user and not httpProxyTuple.useOsProxy:
            for pluginXbrlMethod in self.cntlr.plugins.hooks("Proxy.HTTPAuthenticate"):
                pluginXbrlMethod(self.cntlr)

            for pluginXbrlMethod in self.cntlr.plugins.hooks("Proxy.HTTPNtlmAuthHandler"):
                HTTPNtlmAuthHandler = pluginXbrlMethod()
                if HTTPNtlmAuthHandler is not None:
                    self.hasNTLM = True

            if not self.hasNTLM: # try for python site-packages ntlm
                try:
                    from ntlm import HTTPNtlmAuthHandler # type: ignore[import-not-found,no-redef]
                    self.hasNTLM = True
                except ImportError:
                    pass

            if self.hasNTLM:
                _proxyDirFmt = proxyDirFmt(httpProxyTuple)
                assert _proxyDirFmt is not None
                pwrdmgr = proxyhandlers.HTTPPasswordMgrWithDefaultRealm()
                pwrdmgr.add_password(None, _proxyDirFmt["http"], httpProxyTuple.user or "", httpProxyTuple.password or "")
                self.proxy_handler = proxyhandlers.ProxyHandler({})
                self.proxy_auth_handler = proxyhandlers.ProxyBasicAuthHandler(pwrdmgr)
                self.http_auth_handler = proxyhandlers.HTTPBasicAuthHandler(pwrdmgr)
                self.ntlm_auth_handler = HTTPNtlmAuthHandler.HTTPNtlmAuthHandler(pwrdmgr)
                proxyHandlers = [self.proxy_handler, self.ntlm_auth_handler, self.proxy_auth_handler, self.http_auth_handler]

        if not self.hasNTLM:
            self.proxy_handler = proxyhandlers.ProxyHandler(proxyDirFmt(httpProxyTuple))
            self.proxy_auth_handler = proxyhandlers.ProxyBasicAuthHandler()
            self.http_auth_handler = proxyhandlers.HTTPBasicAuthHandler()
            proxyHandlers = [self.proxy_handler, self.proxy_auth_handler, self.http_auth_handler]

        # Store handlers without SSL and invalidate the cached opener.
        # The SSL context and opener are built lazily on first network request.
        self._baseProxyHandlers = list(proxyHandlers)
        self._opener = None

    @property
    def opener(self) -> proxyhandlers.OpenerDirector:
        if self._opener is None:
            handlers = list(self._baseProxyHandlers)
            if ssl:
                # Both imports are slow to load, so we do them lazily here when
                # we know we'll need them.
                import certifi
                import truststore

                context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                # Include certifi certificates (Mozilla's carefully curated
                # collection) for systems with outdated certs.
                context.load_verify_locations(cafile=certifi.where())
                if self.noCertificateCheck:  # this is required in some Akamai environments, such as sec.gov
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                handlers.append(proxyhandlers.HTTPSHandler(context=context))
            self._opener = proxyhandlers.build_opener(*handlers)
            self._opener.addheaders = [
                ("User-Agent", self.httpUserAgent),
                ("Accept-Encoding", "gzip, deflate"),
            ]
        return self._opener

    def normalizeFilepath(self, filepath: str, url: str, cacheDir: str | None = None) -> str:
        """
        Perform any necessary transformations to filepath.
        :param filepath: Filepath to normalize.
        :param url: Original URL (for http/https redirect).
        :param cacheDir: Cache root directory.
        :return: Normalized filepath.
        """
        if cacheDir is None:
            cacheDir = self.cacheDir

        if self.httpsRedirect:
            if not os.path.exists(filepath):
                # if enabled, check for missing files in their inverse http/https cache directory
                redirect = None
                if url.startswith("http://"):
                    redirect = self.urlToCacheFilepath("https" + url[4:], cacheDir=cacheDir)
                elif url.startswith("https://"):
                    redirect = self.urlToCacheFilepath("http" + url[5:], cacheDir=cacheDir)

                if redirect and os.path.exists(redirect):
                    filepath = redirect

        if filepath.endswith("/"):
            filepath += DIRECTORY_INDEX_FILE

        if os.sep == "\\":
            filepath = filepath.replace("/", "\\")

        return filepath

    def normalizeUrl(self, url: str | None, base: str | None = None) -> Any:
        cacheKey = (url, base)
        if result := self._normalizeUrlCache.get(cacheKey):
            return result

        if url:
            url = url.removeprefix("file://")
            url = url.removeprefix("file:\\")

        normedPath: str | None
        if url and not (isHttpUrl(url) or isLegacyAbs(url)):
            if base is not None and not isHttpUrl(base) and "%" in url:
                url = unquote(url)

            if base:
                if isHttpUrl(base):
                    scheme, sep, path = base.partition("://")
                    normedPath = scheme + sep + posixpath.normpath(os.path.dirname(path) + "/" + url)
                else:
                    if "%" in base:
                        base = unquote(base)
                    normedPath = os.path.normpath(os.path.join(os.path.dirname(base), url))

            else: # includes base == '' (for forcing relative path)
                normedPath = url

            normedPath = normedPath.removeprefix("file://")
            normedPath = normedPath.removeprefix("file:\\")

            # no base, not normalized, must be relative to current working directory
            if base is None and not isLegacyAbs(url):
                normedPath = os.path.abspath(normedPath)
        else:
            normedPath = url

        if normedPath:
            if isHttpUrl(normedPath):
                scheme, sep, pathpart = normedPath.partition("://")
                pathpart = pathpart.replace("\\","/")
                endingSep = "/" if pathpart[-1] == "/" else ""  # normpath drops ending directory separator
                normedPath = scheme + "://" + posixpath.normpath(pathpart) + endingSep
            else:
                normedPath = os.path.normpath(normedPath)
                if normedPath.startswith(self.cacheDir):
                    normedPath = self.cacheFilepathToUrl(normedPath)

        self._normalizeUrlCache[cacheKey] = normedPath
        return normedPath

    def encodeForFilename(self, pathpart: str) -> str:
        return self.encodeFileChars.sub(lambda m: "^{0:03}".format(ord(m.group(0))), pathpart)

    def _fallbackRedirect(self, url: str, originalFilepath: str, cacheDir: str) -> str:
        """
        If the original URL does not map to an existing cache file,
        we'll check each fallback redirect pattern to see if modifying
        the URL yields a path to a file that does exist in the cache.
        If none is found, the original filepath is returned.
        :param url: The requested URL.
        :param originalFilepath: The original mapped filepath.
        :return: An existing redirected path or the original filepath.
        """
        if os.path.exists(originalFilepath):
            return originalFilepath

        for fromPattern, toPattern in self._redirectFallbackMap.items():
            match = fromPattern.match(url)
            if not match:
                continue

            redirectUrl = toPattern.format(*match.groups())
            redirectFilepath = self.urlToCacheFilepath(
                redirectUrl,
                cacheDir,
                useRedirectFallback=False  # prevent infinite recursion
            )
            if os.path.exists(redirectFilepath):
                if self.cntlr.modelManager.modelXbrl:
                    self.cntlr.modelManager.modelXbrl.warning(
                        codes="arelle:redirectedUrl",
                        msg="Redirected URL from %(url)s to %(redirectUrl)s",
                        args={"url": url, "redirectUrl": redirectUrl},
                        file=redirectUrl
                    )
                else:
                    self.cntlr.addToLog(
                        messageCode="arelle:redirectedUrl",
                        message="Redirected URL from %(url)s to %(redirectUrl)s",
                        messageArgs={"url": url, "redirectUrl": redirectUrl},
                        file=redirectUrl,
                        level=logging.WARNING,
                    )
                return redirectFilepath

        for fromUrlPrefix, toUrlPrefixes in XBRL_ORG_CACHE_REDIRECTS.items():
            if url.startswith(fromUrlPrefix):
                for toUrlPrefix in toUrlPrefixes:
                    redirectFilepath = self.urlToCacheFilepath(
                        toUrlPrefix + url[len(fromUrlPrefix):],
                        cacheDir,
                        useRedirectFallback=False
                    )
                    if os.path.exists(redirectFilepath):
                        return redirectFilepath
                break
        return originalFilepath

    def urlToCacheFilepath(self, url: str, cacheDir: str | None = None, useRedirectFallback: bool = True) -> str:
        """
        Converts `url` into the corresponding cache filepath in `cacheDir.
        :param url: URL to convert.
        :param cacheDir: Cache root directory.
        :param useRedirectFallback: Whether to use fallback redirects.
        :return: Cache filepath.
        """
        if cacheDir is None:
            cacheDir = self.cacheDir

        scheme, sep, path = url.partition("://")
        filepath = [cacheDir, scheme]
        pathparts = path.split("/")
        user: str | None
        user, sep, server = pathparts[0].partition("@")
        if not sep:
            server = user
            user = None

        host, sep, port = server.partition(":")
        filepath.append(self.encodeForFilename(host))
        if port:
            filepath.append("^port" + port)

        if user:
            filepath.append("^user" + self.encodeForFilename(user) ) # user may have : or other illegal chars

        filepath.extend(self.encodeForFilename(pathpart) for pathpart in pathparts[1:])
        if url.endswith("/"):  # default index file
            filepath.append(DIRECTORY_INDEX_FILE)

        joined_filepath = os.sep.join(filepath)
        if useRedirectFallback:
            return self._fallbackRedirect(url, joined_filepath, cacheDir)

        return joined_filepath

    def cacheFilepathToUrl(self, cacheFilepath: str, cacheDir: str | None = None) -> str:
        if cacheDir is None:
            cacheDir = self.cacheDir
        urlparts = cacheFilepath[len(cacheDir)+1:].split(os.sep)
        urlparts[0] += ":/"  # add separator between http and file parts, less one '/'
        if len(urlparts) > 2:
            if urlparts[2].startswith("^port"):
                urlparts[1] += ":" + urlparts[2][5:]  # the port number
                del urlparts[2]
            if len(urlparts) > 2 and urlparts[2].startswith("^user"):
                urlparts[1] = urlparts[2][5:] + "@" + urlparts[1]  # the user part
                del urlparts[2]
        if urlparts[-1] == DIRECTORY_INDEX_FILE:
            urlparts[-1] = ""  # restore default index file syntax
        return "/".join(self.decodeFileChars  # remove cacheDir part
                        .sub(lambda c: chr( int(c.group(0)[1:]) ), # remove ^nnn encoding
                         urlpart) for urlpart in urlparts)

    def getfilename(
            self,
            url: str | None,
            base: str | None = None,
            reload: bool = False,
            checkModifiedTime: bool = False,
            normalize: bool = False,
            filenameOnly: bool = False,
            allowTransformation: bool = True
        ) -> str | None:
        if allowTransformation:
            for pluginXbrlMethod in self.cntlr.plugins.hooks("WebCache.TransformURL"):
                url, final = pluginXbrlMethod(self.cntlr, url, base)
                if final:
                    return url  # type: ignore[no-any-return]

        if url is None:
            return url

        if base is not None or normalize:
            url = self.normalizeUrl(url, base)

        # Handle non-http, non-https URLS
        urlScheme, schemeSep, urlSchemeSpecificPart = url.partition("://")
        if not schemeSep or urlScheme not in ("http", "https"):
            if url.startswith("file://"): url = url[7:]
            elif url.startswith("file:\\"): url = url[6:]

            if os.sep == "\\":
                url = url.replace("/", "\\")

            return url

        # Handle archive URLs with recursive call
        _archiveFileNameParts = archiveFilenameParts(url)
        if _archiveFileNameParts:
            _archiveFilename = self.getfilename(
                _archiveFileNameParts[0],
                reload=reload,
                checkModifiedTime=checkModifiedTime
            )
            if _archiveFilename:
                return os.path.join(_archiveFilename, _archiveFileNameParts[1])

            return None

        # Generate cache filepath from url
        filepath = self.urlToCacheFilepath(url)

        # Handle server web cache
        if self.cacheDir == SERVER_WEB_CACHE:
            # server web-cached files are downloaded when opening to prevent excessive memcache api calls
            return filepath

        # Make any necessary transformations to filepath
        filepath = self.normalizeFilepath(filepath, url)
        filepathExists = os.path.exists(filepath)

        # If cache filepath does not exist, try built-in cache
        if self.workOffline and not filepathExists:
            builtInFilepath = self.normalizeFilepath(self.urlToCacheFilepath(url, cacheDir=self.builtInCacheDir), url)
            if os.path.exists(builtInFilepath):
                return builtInFilepath

        # Return filepath now if configured not to download
        if self.workOffline or filenameOnly:
            return filepath

        # Download without checking age if configured to do so or file does not exist
        if reload or not filepathExists:
            return filepath if self._downloadFileWithLock(url, filepath) else None

        # Determine if file has aged out of cache, return filepath if not
        if url in self.cachedUrlCheckTimes and not checkModifiedTime:
            cachedTime = calendar.timegm(time.strptime(self.cachedUrlCheckTimes[url], "%Y-%m-%dT%H:%M:%S UTC"))
        else:
            cachedTime = 0
        timeNow = time.time()
        if timeNow - cachedTime <= self.maxAgeSeconds:
            return filepath

        # If we determine that the web version is newer, download it
        if self._checkIfNewerOnWeb(url, filepath):
            self._downloadFileWithLock(url, filepath, retrievingDueToRecheckInterval=True)
            # Whether the download is successful or not, we know `filepath` exists, so return it.
            return filepath

        # Otherwise, use existing file
        self.cachedUrlCheckTimes[url] = WebCache._getTimeString(timeNow)
        self.cachedUrlCheckTimesModified = True
        return filepath

    def _checkIfNewerOnWeb(self, url: str, filepath: str) -> bool:
        """

        :param url: URL to retrieve web timestamp from
        :param filepath: Filepath to retrieve local timestamp from
        :return:
        """
        # quotedUrl has scheme-specific-part quoted except for parameter separators
        quotedUrl = WebCache._quotedUrl(url)
        try:  # no provision here for proxy authentication!!!
            remoteFileTime = lastModifiedTime(self.getheaders(quotedUrl))
            if remoteFileTime and remoteFileTime > os.path.getmtime(filepath):
                return True
        except:
            pass  # for now, forget about authentication here
        return False

    @staticmethod
    def _getTimeString(timeValue: float) -> str:
        """
        :param timeValue: time in seconds since the epoch, in UTC
        :return: UTC-formatted string representation of `timeValue`
        """
        return time.strftime("%Y-%m-%dT%H:%M:%S UTC", time.gmtime(timeValue))

    @staticmethod
    def _quotedUrl(url: str) -> str:
        """
        :param url:
        :return: `url` with scheme-specific-part quoted except for parameter separators
        """
        parts = urlsplit(url)

        # RFC 3986 safe characters: https://www.ietf.org/rfc/rfc3986.txt
        pathSafe = "/:@!$&'()*+,;="       # path allows sub-delims, ":" and "@"
        querySafe = "&=:/?@!$'()*+,;[]"   # query allows pchar + "/" + "?"

        quotedPath = quote(parts.path, safe=pathSafe)
        quotedQuery = quote(parts.query, safe=querySafe)

        return urlunsplit((parts.scheme, parts.netloc, quotedPath, quotedQuery, parts.fragment))

    @staticmethod
    def _getFileTimestamp(path: str) -> float:
        try:
            stats = Path(path).stat()
            return max(stats.st_ctime, stats.st_mtime)
        except FileNotFoundError:
            return 0

    def _downloadFileWithLock(
            self,
            url: str,
            filepath: str,
            retrievingDueToRecheckInterval: bool = False,
            retryCount: int = 5
        ) -> bool:
        # Defer import of filelock until here since it is not needed for other
        # operations and is slow to import
        from filelock import FileLock, Timeout

        before_timestamp = WebCache._getFileTimestamp(filepath)
        fileInCache = False
        lock = FileLock(filepath + ".lock", timeout=FILE_LOCK_TIMEOUT)
        try:
            with lock.acquire():
                after_timestamp = WebCache._getFileTimestamp(filepath)
                if after_timestamp > before_timestamp:
                    # Another process just downloaded the file, use it instead.
                    fileInCache = True
                else:
                    fileInCache = self._downloadFile(url, filepath, retrievingDueToRecheckInterval, retryCount)
            # Clean up the lock file. The lock context manager releases the file lock but does not delete the lock file.
            # There is a minor race condition when multiple Arelle processes run concurrently. One process may release
            # its lock, and another may acquire it before the first process can delete the lock file. In this case, the
            # first process will suppress the OSError and continue, while the second process will skip downloading the
            # file because the file timestamp has updated, and then remove the lock file before returning.
            with contextlib.suppress(OSError):
                os.remove(lock.lock_file)
        except Timeout:
            self.cntlr.addToLog(_("Unable to obtain exclusive write access to download file. Delete file and retry: %(lockfile)s"),
                                messageCode="webCache:cacheFileLocked",
                                messageArgs={"lockfile": lock.lock_file},
                                level=logging.ERROR)
        return fileInCache

    def _downloadFile(
            self,
            url: str,
            filepath: str,
            retrievingDueToRecheckInterval: bool = False,
            retryCount: int = 5
        ) -> bool:
        """
        Downloads the file at `url` to a temporary location before copying it to `filepath`.
        :param url: Web resource to download.
        :param filepath: End destination for downloaded file.
        :param retrievingDueToRecheckInterval: Determines how errors are handled when download is part of a cache recheck.
        :param retryCount: Number of times to retry download.
        :return: Whether `filepath` should now be used.
        """
        temporaryFilename = Path(f"{filepath}.tmp")
        fileExt = os.path.splitext(filepath)[1]
        timeNowStr = WebCache._getTimeString(time.time())
        quotedUrl = WebCache._quotedUrl(url)

        filedir = os.path.dirname(filepath)
        os.makedirs(filedir, exist_ok=True)
        # Retrieve over HTTP and cache, using rename to avoid collisions
        # self.modelManager.addToLog('web caching: {0}'.format(url))

        # download to a temporary name so it is not left readable corrupted if download fails
        initialRetryCount = retryCount
        transientRetryWaitSeconds = 0.0
        while retryCount > 0:
            try:
                self.progressUrl = url
                savedfile, headers, initialBytes = self.retrieve(
                    quotedUrl,
                    filename=str(temporaryFilename),
                    reporthook=self.reportProgress
                )

                # check if this is a real file or a wifi or web logon screen
                if fileExt in {".xsd", ".xml", ".xbrl"}:
                    if b"<html" in initialBytes:
                        if retrievingDueToRecheckInterval:
                            err = "file contents appear to be an html logon request"
                            self.internetRecheckFailedRecovery(url, err, timeNowStr)
                            return True
                        response = None  # found possible logon request
                        if self.cntlr.hasGui:
                            response = self.cntlr.internet_logon(url, quotedUrl,
                                                                 _("Unexpected HTML in {0}").format(url),
                                                                 _("Is this a logon page? If so, click 'yes', else click 'no' if it is the expected XBRL content, or 'cancel' to abort retrieval: \n\n{0}")
                                                                 .format(initialBytes[:1500]))
                        if response == "retry":
                            retryCount -= 1
                            continue
                        elif response != "no":
                            self.cntlr.addToLog(_("Web file appears to be an html logon request, not retrieved: %(URL)s \nContents: \n%(contents)s"),
                                                messageCode="webCache:invalidRetrieval",
                                                messageArgs={"URL": url, "contents": initialBytes},
                                                level=logging.ERROR)
                            return False

                retryCount = 0
            except (ContentTooShortError, IncompleteRead) as err:
                if retrievingDueToRecheckInterval:
                    self.internetRecheckFailedRecovery(url, err, timeNowStr)
                    return True
                if retryCount > 1:
                    self.cntlr.addToLog(_("%(error)s \nunsuccessful retrieval of %(URL)s \n%(retryCount)s retries remaining"),
                                        messageCode="webCache:retryingOperation",
                                        messageArgs={"error": err, "URL": url, "retryCount": retryCount},
                                        level=logging.ERROR)
                    retryCount -= 1
                    continue
                self.cntlr.addToLog(_("%(error)s \nretrieving %(URL)s"),
                                    messageCode="webCache:contentTooShortError",
                                    messageArgs={"URL": url, "error": err},
                                    level=logging.ERROR)
                temporaryFilename.unlink(missing_ok=True)
                return False
                # handle file is bad
            except (HTTPError, URLError) as err:
                try:
                    tryWebAuthentication = False
                    if isinstance(err, HTTPError) and err.code == 401:
                        tryWebAuthentication = True
                        if "www-authenticate" in err.hdrs:
                            match = re.match('[ \t]*([^ \t]+)[ \t]+realm="([^"]*)"', err.hdrs["www-authenticate"])
                            if match:
                                scheme, realm = match.groups()
                                if scheme.lower() == "basic":
                                    auth_host = os.path.dirname(quotedUrl)
                                    userPwd = self.cntlr.internet_user_password(auth_host, realm)
                                    if isinstance(userPwd, (tuple, list)):
                                        self.http_auth_handler.add_password(
                                            realm=realm,
                                            uri=auth_host,
                                            user=userPwd[0],
                                            passwd=userPwd[1]
                                        ) # type: ignore[call-arg]
                                        retryCount -= 1
                                        continue
                                self.cntlr.addToLog(_("'%(scheme)s' www-authentication for realm '%(realm)s' is required to access %(URL)s\n%(error)s"),
                                                    messageCode="webCache:unsupportedWWWAuthentication",
                                                    messageArgs={"scheme": scheme, "realm": realm, "URL": url, "error": err},
                                                    level=logging.ERROR)
                    elif isinstance(err, HTTPError) and err.code == 407:
                        tryWebAuthentication = True
                        if "proxy-authenticate" in err.hdrs:
                            match = re.match('[ \t]*([^ \t]+)[ \t]+realm="([^"]*)"', err.hdrs["proxy-authenticate"])
                            if match:
                                scheme, realm = match.groups()
                                host = self.proxy_handler.proxies.get("http") # type: ignore[attr-defined]
                                if scheme.lower() == "basic":
                                    userPwd = self.cntlr.internet_user_password(host, realm)
                                    if isinstance(userPwd, (tuple, list)):
                                        self.proxy_auth_handler.add_password(
                                            realm=realm,
                                            uri=host,
                                            user=userPwd[0],
                                            passwd=userPwd[1]
                                            ) # type: ignore[call-arg]
                                        retryCount -= 1
                                        continue
                                self.cntlr.addToLog(_("'%(scheme)s' proxy-authentication for realm '%(realm)s' is required to access %(URL)s\n%(error)s"),
                                                    messageCode="webCache:unsupportedProxyAuthentication",
                                                    messageArgs={"scheme": scheme, "realm": realm, "URL": url, "error": err},
                                                    level=logging.ERROR)
                    if retrievingDueToRecheckInterval:
                        self.internetRecheckFailedRecovery(url, err, timeNowStr)
                        return True
                    if tryWebAuthentication:
                        # check if single signon is requested (on first retry)
                        if retryCount == RETRIEVAL_RETRY_COUNT:
                            for pluginXbrlMethod in self.cntlr.plugins.hooks("Proxy.HTTPAuthenticate"):
                                if pluginXbrlMethod(self.cntlr): # true if succeessful single sign on
                                    retryCount -= 1
                                    break
                            if retryCount < RETRIEVAL_RETRY_COUNT:
                                continue # succeeded
                        # may be a web login authentication request
                        response = None  # found possible logon request
                        if self.cntlr.hasGui:
                            response = self.cntlr.internet_logon(
                                url,
                                quotedUrl,
                                _("HTTP {0} authentication request").format(err.code), # type: ignore[attr-defined]
                                _("Is browser-based internet access authentication possible? If so, click 'yes', or 'cancel' to abort retrieval: \n\n{0}")
                                .format(url)
                            )
                        if response == "retry":
                            retryCount -= 1
                            continue
                        elif response != "no":
                            self.cntlr.addToLog(
                                _("Web file HTTP 401 (authentication required) response, not retrieved: %(URL)s"),
                                messageCode="webCache:authenticationRequired",
                                messageArgs={"URL": url},
                                level=logging.ERROR
                                )
                            return False

                except AttributeError:
                    pass
                if retrievingDueToRecheckInterval:
                    self.internetRecheckFailedRecovery(url, err, timeNowStr)
                    return True
                if retryCount > 1 and WebCache._isTransientRetrievalError(err):
                    delay = WebCache._transientRetryDelay(err, initialRetryCount - retryCount)
                    # A delay the budget cannot accommodate ends the retries.  It is not shortened: a request
                    # repeated before the delay a server asked for in Retry-After may draw its penalties.
                    if transientRetryWaitSeconds + delay <= TRANSIENT_RETRY_WAIT_BUDGET_SECONDS:
                        self.cntlr.addToLog(_("%(error)s \nunsuccessful retrieval of %(URL)s \n%(retryCount)s retries remaining, retrying in %(delay)s seconds"),
                                            messageCode="webCache:retryingOperation",
                                            messageArgs={"error": err, "URL": url, "retryCount": retryCount - 1, "delay": f"{delay:g}"},
                                            level=logging.ERROR)
                        time.sleep(delay)
                        transientRetryWaitSeconds += delay
                        retryCount -= 1
                        continue
                self.cntlr.addToLog(_("%(error)s \nretrieving %(URL)s"),
                                    messageCode="webCache:retrievalError",
                                    messageArgs={"error": err.reason if hasattr(err, "reason") else err,
                                                 "URL": url},
                                    level=logging.ERROR)
                return False

            except Exception as err:
                if retryCount > 1:
                    self.cntlr.addToLog(_("%(error)s \nunsuccessful retrieval of %(URL)s \n%(retryCount)s retries remaining"),
                                        messageCode="webCache:retryingOperation",
                                        messageArgs={"error": err, "URL": url, "retryCount": retryCount},
                                        level=logging.ERROR)
                    retryCount -= 1
                    continue
                if retrievingDueToRecheckInterval:
                    self.internetRecheckFailedRecovery(url, err, timeNowStr)
                    return True
                if self.cntlr.hasGui:
                    self.cntlr.addToLog(_("%(error)s \nunsuccessful retrieval of %(URL)s \nswitching to work offline"),
                                        messageCode="webCache:attemptingOfflineOperation",
                                        messageArgs={"error": err, "URL": url},
                                        level=logging.ERROR)
                    # try working offline
                    self.workOffline = True
                    return False
                else:  # don't switch offline unexpectedly in scripted (batch) operation
                    self.cntlr.addToLog(_("%(error)s \nunsuccessful retrieval of %(URL)s"),
                                        messageCode="webCache:unsuccessfulRetrieval",
                                        messageArgs={"error": err, "URL": url},
                                        level=logging.ERROR)
                    temporaryFilename.unlink(missing_ok=True)
                    return False

            # rename temporarily named downloaded file to desired name
            try:
                if os.path.isdir(filepath):
                    try:
                        shutil.rmtree(filepath)
                    except FileNotFoundError:
                        pass
                else:
                    Path(filepath).unlink(missing_ok=True)
            except Exception as err:
                self.cntlr.addToLog(_("%(error)s \nUnsuccessful removal of prior file %(filepath)s \nPlease remove with file manager."),
                                    messageCode="webCache:cachedPriorFileLocked",
                                    messageArgs={"error": err, "filepath": filepath},
                                    level=logging.ERROR)
            try:
                temporaryFilename.rename(filepath)
                if self._logDownloads:
                    self.cntlr.addToLog(_("Downloaded %(URL)s"),
                                        messageCode="webCache:download",
                                        messageArgs={"URL": url, "filepath": filepath},
                                        level=logging.INFO)
            except Exception as err:
                self.cntlr.addToLog(_("%(error)s \nUnsuccessful renaming of downloaded file to active file %(filepath)s \nPlease remove with file manager."),
                                    messageCode="webCache:cacheDownloadRenamingError",
                                    messageArgs={"error": err, "filepath": filepath},
                                    level=logging.ERROR)
            webFileTime = lastModifiedTime(headers)
            if webFileTime: # set mtime to web mtime
                os.utime(filepath,(webFileTime,webFileTime))
            self.cachedUrlCheckTimes[url] = timeNowStr
            self.cachedUrlCheckTimesModified = True
            return True
        return False

    @staticmethod
    def _isTransientRetrievalError(err: HTTPError | URLError) -> bool:
        """
        Whether a failed request may succeed if repeated.
        :param err: Error raised by the request.
        :return: True for an HTTP status of a transient server condition (TRANSIENT_HTTP_STATUS_CODES), or for a
            timeout or dropped connection while connecting; False for other failures, such as 404 Not Found.
        """
        if isinstance(err, HTTPError):
            return err.code in TRANSIENT_HTTP_STATUS_CODES
        return isinstance(err.reason, (TimeoutError, ConnectionError))

    @staticmethod
    def _transientRetryDelay(err: HTTPError | URLError, retriesMade: int) -> float:
        """
        Seconds to wait before repeating a request that failed with a transient condition.
        :param err: Error raised by the request.
        :param retriesMade: Number of retries already made for this download.
        :return: The server's Retry-After header, in seconds or as an HTTP date, when given; otherwise a delay
            that doubles with each retry, starting from TRANSIENT_RETRY_BASE_DELAY_SECONDS.
        """
        headers = err.headers if isinstance(err, HTTPError) else None
        retryAfter = headers.get("Retry-After") if headers is not None else None
        if retryAfter:
            retryAfter = retryAfter.strip()
            if retryAfter.isdigit():
                return float(retryAfter)
            retryAfterTime = email_parsedate(retryAfter)
            if retryAfterTime is not None:
                return max(calendar.timegm(retryAfterTime) - time.time(), 0.0)
        return TRANSIENT_RETRY_BASE_DELAY_SECONDS * 2.0 ** retriesMade

    def internetRecheckFailedRecovery(self, url: str, err: str | Exception, timeNowStr: str) -> None:
        self.cntlr.addToLog(_("During refresh of web file ignoring error: %(error)s for %(URL)s"),
                            messageCode="webCache:unableToRefreshFile",
                            messageArgs={"URL": url, "error": err},
                            level=logging.INFO)
        # skip this checking cycle, act as if retrieval was ok
        self.cachedUrlCheckTimes[url] = timeNowStr
        self.cachedUrlCheckTimesModified = True

    def reportProgress(self, blockCount: int, blockSize: int, totalSize: int) -> None:
        if totalSize > 0:
            self.cntlr.showStatus(_("web caching {0}: {1:.0f} of {2:.0f} KB").format(
                    self.progressUrl,
                    blockCount * blockSize / 1024,
                    totalSize / 1024))
        else:
            self.cntlr.showStatus(_("web caching {0}: {1:.0f} KB").format(
                    self.progressUrl,
                    blockCount * blockSize / 1024))

    def clear(self) -> None:
        for cachedProtocol in ("http", "https"):
            cachedProtocolDir = os.path.join(self.cacheDir, cachedProtocol)
            try:
                shutil.rmtree(cachedProtocolDir)
            except FileNotFoundError:
                pass

    def getheaders(self, url: str) -> dict[str, str]:
        headers = {}
        if url and isHttpUrl(url):
            try:
                fp = self.opener.open(url, timeout=self.timeout)
                headers = fp.info()
                fp.close()
            except Exception:
                pass

        return headers

    def geturl(self, url: str) -> str | None:  # get the url that the argument url redirects or resolves to
        actualurl = None
        if url and isHttpUrl(url):
            try:
                fp = self.opener.open(url, timeout=self.timeout)
                actualurl = fp.geturl()
                fp.close()
            except Exception:
                pass

        return actualurl

    def retrieve(
            self,
            url: str,
            filename: str | None = None,
            filestream: io.BytesIO | None = None,
            reporthook: Callable[[int, int, int], None] | None = None,
            data: bytes | None = None
        ) -> tuple[str | None, dict[str, str], bytes]:
        # return filename, headers (in dict), initial file bytes (to detect logon requests)
        headers = {}
        initialBytes = b""
        fp = self.opener.open(url, data, timeout=self.timeout)
        tfp: Any
        try:
            headers = fp.info()
            if filename:
                tfp = open(filename, "wb")
            elif filestream:
                tfp = filestream
            else:
                raise ValueError("Either filename or filestream must be provided")

            try:
                bs = 1024*8
                size = -1
                read = 0
                blocknum = 0
                if reporthook:
                    if "content-length" in headers:
                        size = int(headers["Content-Length"])
                    reporthook(blocknum, bs, size)
                isGzipped = "gzip" in headers.get("content-encoding", "")
                if isGzipped:
                    # this magic number can be inferred from the structure of a gzip file
                    decompressor = zlib.decompressobj(16+zlib.MAX_WBITS)
                while 1:
                    block = fp.read(bs)
                    if not block:
                        break
                    if isGzipped:
                        block = decompressor.decompress(block)
                    read += len(block)
                    tfp.write(block)
                    if blocknum == 0:
                        initialBytes = block
                    blocknum += 1
                    if reporthook:
                        reporthook(blocknum, bs, size)
            finally:
                if filename:
                    tfp.close()
        finally:
            if fp:
                fp.close()
        # raise exception if actual size does not match content-length header
        if size >= 0 and read < size:
            raise ContentTooShortError(
                _("retrieval incomplete: got only %i out of %i bytes")
                % (read, size), (filename, headers)) # type: ignore[arg-type]

        if filestream:
            tfp.seek(0)
        return filename, headers, initialBytes

"""
class WebCacheUrlOpener(request.FancyURLopener):
    def __init__(self, cntlr, proxies=None):
        self.cntlr = cntlr
        super(WebCacheUrlOpener, self).__init__(proxies)
        self.version = 'Mozilla/5.0'

    def http_error_401(self, url, fp, errcode, errmsg, headers, data=None, retry=False):
        super(WebCacheUrlOpener, self).http_error_401(url, fp, errcode, errmsg, headers, data, True)

    def http_error_407(self, url, fp, errcode, errmsg, headers, data=None, retry=False):
        super(WebCacheUrlOpener, self).http_error_407(self, url, fp, errcode, errmsg, headers, data, True)

    def prompt_user_passwd(self, host, realm):
        return self.cntlr.internet_user_password(host, realm)
"""
