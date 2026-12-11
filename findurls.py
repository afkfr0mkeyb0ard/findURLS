#!/usr/bin/env python3

import argparse
import gzip
import ipaddress
import json
import os
import re
import threading
import time

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse, urldefrag, parse_qsl

import requests

from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from urllib3.exceptions import InsecureRequestWarning
requests.packages.urllib3.disable_warnings(InsecureRequestWarning)


# ============================================================
# CONFIGURATION
# ============================================================

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
)

PRINT_LOCK = threading.Lock()

SKIP_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".ico", ".svg", ".woff", ".woff2", ".ttf",
    ".eot", ".pdf", ".zip", ".gz", ".mp4",
    ".mp3", ".avi", ".mov", ".exe"
}

STATIC_ATTRIBUTES = [
    "href", "src", "action", "data", "poster",
    "formaction", "cite", "background"
]

# Regexes applied to every textual body (HTML, JS, CSS, JSON, ...).
TEXT_PATTERNS = [
    r"""["'](https?://[^"' ]+)["']""",
    r"""["'](/[^"' ]+)["']""",
    r"""(?:fetch|axios\.get|axios\.post)\s*\(\s*["']([^"']+)""",
    r"""(?:url|endpoint|baseURL)\s*[:=]\s*["']([^"']+)""",
    r"""import\s*\(\s*["']([^"']+\.m?js)"""
]

TEXT_MARKERS = ("text/", "javascript", "json", "xml", "html")


def is_text(content_type):
    """Empty content type is treated as text, as before."""
    return not content_type or any(m in content_type for m in TEXT_MARKERS)


def is_html(content_type):
    return not content_type or "html" in content_type


# ============================================================
# CRAWLER
# ============================================================

class WebCrawler:

    def __init__(
        self,
        target,
        max_depth=None,
        dynamic=False,
        verbose=False,
        delay=0.3,
        timeout=15,
        proxy=None,
        insecure=False,
        user_agent=DEFAULT_USER_AGENT,
        max_pages=1000,
        threads=1
    ):

        self.target = target

        # None = unlimited. 0 = target only. 1 = target + what it references.
        self.max_depth = max_depth

        self.dynamic = dynamic
        self.verbose = verbose

        self.delay = delay
        self.timeout = timeout
        self.max_pages = max_pages

        # Playwright objects are bound to the thread that created them,
        # so dynamic mode always runs sequentially.
        self.threads = 1 if dynamic else max(1, threads)

        self.proxy = proxy
        self.insecure = insecure
        self.user_agent = user_agent

        parsed = urlparse(target)

        self.domain = parsed.hostname
        self.origin = (
            parsed.scheme.lower(),
            parsed.hostname.lower(),
            parsed.port or (
                443 if parsed.scheme == "https" else 80
            )
        )

        self.base_path = Path.cwd() / self.domain
        self.base_path.mkdir(parents=True, exist_ok=True)

        self.target_url = target.rstrip("/") + (
            "/" if parsed.path == "" else ""
        )

        self.root_url = f"{parsed.scheme}://{parsed.netloc}/"

        # Fallback base for relative links when no page URL is given.
        self.base_url = self.target_url

        self.timestamp = str(int(time.time()))

        self.output_file = (
            self.base_path /
            f"urls_{self.timestamp}_{self.domain}.txt"
        )

        self.paths_file = (
            self.base_path /
            f"paths_{self.timestamp}_{self.domain}.txt"
        )

        self.ips_file = (
            self.base_path /
            f"ips_{self.timestamp}_{self.domain}.txt"
        )

        # Protects every shared structure below.
        # Never call a method that takes this lock while holding it.
        self.lock = threading.Lock()

        self.found_urls = set()
        self.done_urls = set()

        self.found_ips = set()
        self.found_paths = set()

        # Endpoint key = (method, normalized URL)
        self.endpoints = defaultdict(set)
        self.endpoint_sources = defaultdict(set)

        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({
            "User-Agent": self.user_agent
        })
        self.session.verify = not insecure

        if proxy:
            self.session.proxies = {
                "http": proxy,
                "https": proxy
            }

        adapter = HTTPAdapter(
            pool_connections=self.threads,
            pool_maxsize=self.threads
        )

        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

        self.browser = None
        self.playwright = None
        self.page = None

    # --------------------------------------------------
    # LOGGING
    # --------------------------------------------------

    def log(self, message):

        with PRINT_LOCK:
            print(message, flush=True)

    # --------------------------------------------------
    # URL NORMALIZATION
    # --------------------------------------------------

    def normalize_url(self, url, base_url=None):

        if not url:
            return None

        url = url.strip()

        if not url:
            return None

        if url.startswith((
            "javascript:",
            "data:",
            "mailto:",
            "tel:",
            "blob:",
            "#"
        )):
            return None

        try:
            # Absolute paths resolve from the application root.
            if url.startswith("/") and not url.startswith("//"):
                resolved = urljoin(self.root_url, url)
            else:
                # Relative paths resolve from the current document
                # (or from <base href> when one is declared).
                base = base_url or self.base_url
                resolved = urljoin(base, url)

            # Remove fragments.
            resolved, _ = urldefrag(resolved)

            parsed = urlparse(resolved)

            if parsed.scheme not in ("http", "https"):
                return None

            if not parsed.hostname:
                return None

            if not self.is_same_origin(resolved):
                return None

            return resolved

        except (ValueError, TypeError):
            return None

    def is_same_origin(self, url):

        parsed = urlparse(url)

        if not parsed.hostname:
            return False

        port = parsed.port or (
            443 if parsed.scheme == "https" else 80
        )

        origin = (
            parsed.scheme.lower(),
            parsed.hostname.lower(),
            port
        )

        return origin == self.origin

    def in_scope(self, url):

        if not url or not self.is_same_origin(url):
            return False

        extension = Path(urlparse(url).path).suffix.lower()

        return extension not in SKIP_EXTENSIONS

    @staticmethod
    def path_prefixes(path):
        """
        '/a/b/c.js' -> {'/a/', '/a/b/', '/a/b/c.js'}
        """

        parts = [part for part in path.split("/") if part]

        prefixes = set()

        for i in range(1, len(parts) + 1):

            prefix = "/" + "/".join(parts[:i])

            if i < len(parts):
                prefix += "/"

            prefixes.add(prefix)

        return prefixes

    # --------------------------------------------------
    # ENDPOINT STORAGE
    # --------------------------------------------------

    def add_endpoint(
        self,
        url,
        method="GET",
        params=None,
        source="static"
    ):

        url = self.normalize_url(url)

        if not url:
            return None

        method = method.upper()
        parsed = urlparse(url)

        key = (method, url)

        with self.lock:

            # Every endpoint gets an entry, even without parameters.
            endpoint_params = self.endpoints[key]

            for name, _ in parse_qsl(
                parsed.query,
                keep_blank_values=True
            ):
                endpoint_params.add(name)

            if params:
                endpoint_params.update(str(p) for p in params)

            self.endpoint_sources[key].add(source)

            self.found_urls.add(url)

            self.found_paths.update(
                self.path_prefixes(parsed.path)
            )

        return url

    def record(self, raw, base_url, source, found,
               method="GET", params=None):
        """
        Normalize a raw link against base_url, store it,
        and add the resulting URL to `found`.
        """

        url = self.normalize_url(raw, base_url)

        if not url:
            return

        self.add_endpoint(
            url,
            method=method,
            params=params,
            source=source
        )

        found.add(url)

    # --------------------------------------------------
    # HTTP REQUEST
    # --------------------------------------------------

    def make_request(self, url):

        try:
            return self.session.get(
                url,
                timeout=self.timeout,
                allow_redirects=True
            )

        except requests.RequestException as error:
            self.log(
                f"[!] Request error: {url} ({error})"
            )
            return None

    # --------------------------------------------------
    # CONTENT ANALYSIS (same pipeline for every resource)
    # --------------------------------------------------

    def analyse_body(self, content, document_url, content_type):
        """
        Extract links from one fetched resource.

        Every textual resource goes through the regex patterns.
        HTML resources additionally go through tag attributes and forms.
        Returns the set of in-scope URLs found.
        """

        found = set()

        if not content or not is_text(content_type):
            return found

        self.extract_ips(content)

        base_url = document_url

        if is_html(content_type):
            soup = BeautifulSoup(content, "html.parser")

            # <base href> changes how every relative link resolves.
            base_url = self._declared_base(soup, document_url)

            found |= self.parse_html(soup, document_url, base_url)

        found |= self.parse_text(content, base_url)

        return found

    @staticmethod
    def _declared_base(soup, document_url):

        base_tag = soup.find("base", href=True)

        if base_tag:
            declared = urljoin(document_url, base_tag["href"])

            if urlparse(declared).scheme in ("http", "https"):
                return declared

        return document_url

    def parse_html(self, soup, document_url, base_url):

        found = set()

        # Links and resources.
        for tag in soup.find_all(True):

            for attribute in STATIC_ATTRIBUTES:

                value = tag.get(attribute)

                if value:
                    self.record(value, base_url, "html", found)

        # Form parameter names, without submitting forms.
        # A form without action submits to the document URL.
        for form in soup.find_all("form"):

            method = form.get("method", "GET").upper()

            if method not in ("GET", "POST"):
                continue

            names = set()

            for element in form.find_all(
                ["input", "select", "textarea", "button"]
            ):

                name = element.get("name")

                if name:
                    names.add(name)

            self.record(
                form.get("action") or document_url,
                base_url,
                "html_form",
                found,
                method=method,
                params=names
            )

        return found

    def parse_text(self, content, base_url):

        found = set()

        if not content:
            return found

        for pattern in TEXT_PATTERNS:

            for match in re.findall(
                pattern,
                content,
                re.IGNORECASE
            ):

                self.record(match, base_url, "text", found)

        return found

    # --------------------------------------------------
    # DYNAMIC BROWSER
    # --------------------------------------------------

    def start_browser(self):

        try:
            from playwright.sync_api import sync_playwright

        except ImportError:
            raise RuntimeError(
                "Playwright missing. Install with: "
                "pip install playwright && "
                "playwright install chromium"
            )

        self.playwright = sync_playwright().start()

        launch_options = {
            "headless": True
        }

        if self.proxy:
            launch_options["proxy"] = {
                "server": self.proxy
            }

        self.browser = self.playwright.chromium.launch(
            **launch_options
        )

        context = self.browser.new_context(
            ignore_https_errors=self.insecure,
            user_agent=self.user_agent
        )

        self.page = context.new_page()

        self.page.on(
            "request",
            self.capture_browser_request
        )

        self.log("[+] Dynamic browser started")

    def capture_browser_request(self, request):

        # This runs inside Playwright's event dispatch. An exception that
        # escapes here breaks the sync API for the rest of the session,
        # so everything is guarded.
        try:
            self._capture_browser_request(request)

        except Exception as error:
            self.log(f"[!] Request capture error: {error}")

    @staticmethod
    def request_body_text(request):
        """
        Body as text, tolerant to binary payloads.
        post_data decodes as UTF-8 and crashes on binary bodies,
        so the raw buffer is used instead.
        """

        try:
            raw = request.post_data_buffer

        except Exception:
            return None

        if not raw:
            return None

        encoding = request.headers.get("content-encoding", "").lower()

        if "gzip" in encoding:
            try:
                raw = gzip.decompress(raw)

            except (OSError, EOFError):
                pass

        return raw.decode("utf-8", errors="replace")

    def _capture_browser_request(self, request):

        url = self.normalize_url(request.url)

        if not url:
            return

        method = request.method.upper()

        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            return

        params = set()

        parsed = urlparse(url)

        for name, _ in parse_qsl(
            parsed.query,
            keep_blank_values=True
        ):
            params.add(name)

        body = self.request_body_text(request)

        content_type = request.headers.get(
            "content-type", ""
        ).lower()

        if body and method in ("POST", "PUT", "PATCH"):

            if "application/x-www-form-urlencoded" in content_type:

                for name, _ in parse_qsl(
                    body,
                    keep_blank_values=True
                ):
                    params.add(name)

            elif "multipart/form-data" in content_type:

                for match in re.findall(r'name="([^"]+)"', body):
                    params.add(match)

            elif "application/json" in content_type:

                # Extract JSON key names without storing values.
                def extract_keys(obj):

                    if isinstance(obj, dict):
                        for key, value in obj.items():
                            params.add(str(key))
                            extract_keys(value)

                    elif isinstance(obj, list):
                        for item in obj:
                            extract_keys(item)

                try:
                    extract_keys(json.loads(body))
                except (ValueError, TypeError):
                    pass

        self.add_endpoint(
            url,
            method=method,
            params=params,
            source="browser_network"
        )

        if self.verbose:
            self.log(f"[DYNAMIC] {method} {url}")

    def dynamic_visit(self, url):

        found = set()

        if not self.page or not self.is_same_origin(url):
            return found

        try:
            self.log(f"[BROWSER] Visiting {url}")

            self.page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.timeout * 1000
            )

            self.page.wait_for_timeout(1500)

            rendered_url = self.page.url

            found |= self.analyse_body(
                self.page.content(),
                rendered_url,
                "text/html"
            )

            self.add_endpoint(
                rendered_url,
                method="GET",
                source="browser_navigation"
            )

        except Exception as error:
            self.log(f"[!] Browser error: {error}")

        return found

    def stop_browser(self):

        if self.browser:
            self.browser.close()

        if self.playwright:
            self.playwright.stop()

    # --------------------------------------------------
    # IP EXTRACTION
    # --------------------------------------------------

    def extract_ips(self, content):

        if not content:
            return

        candidates = re.findall(
            r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
            content
        )

        for candidate in candidates:

            try:
                ip = ipaddress.ip_address(candidate)

                if ip.version == 4:
                    with self.lock:
                        self.found_ips.add(candidate)

            except ValueError:
                continue

    # --------------------------------------------------
    # CRAWLER
    # --------------------------------------------------

    def process_page(self, url, depth):
        """
        Fetch one resource and analyse it. Returns the in-scope URLs
        it references. Runs in a worker thread when --threads > 1;
        it never touches the crawl queue.
        """

        found = set()

        try:
            self.log(f"\n[+] Scanning {url} (depth {depth})")

            response = self.make_request(url)

            if response is not None:

                for redirect in response.history:
                    self.record(
                        redirect.url, None, "redirect", found
                    )

                final_url = self.add_endpoint(
                    response.url, source="http"
                )

                if final_url:
                    found.add(final_url)

                content_type = response.headers.get(
                    "content-type", ""
                ).lower()

                found |= self.analyse_body(
                    response.text,
                    response.url,
                    content_type
                )

                if self.dynamic and is_html(content_type):
                    found |= self.dynamic_visit(url)

            if self.delay:
                time.sleep(self.delay)

        except Exception as error:
            self.log(f"[!] Unexpected error on {url}: {error}")

        return found

    def crawl(self):

        first = self.normalize_url(self.target)

        if not first:
            return

        executor = (
            ThreadPoolExecutor(max_workers=self.threads)
            if self.threads > 1 else None
        )

        queued = {first}
        level = [first]
        depth = 0

        try:

            while level and len(self.done_urls) < self.max_pages:

                # Select this level's batch, respecting max_pages.
                batch = []

                for url in level:

                    if len(self.done_urls) + len(batch) >= self.max_pages:
                        break

                    if self.should_skip_visit(url):
                        continue

                    batch.append(url)

                if not batch:
                    break

                self.done_urls.update(batch)

                if executor and len(batch) > 1:
                    futures = [
                        executor.submit(self.process_page, url, depth)
                        for url in batch
                    ]
                    results = [f.result() for f in as_completed(futures)]

                else:
                    results = [
                        self.process_page(url, depth)
                        for url in batch
                    ]

                # Persist once per level, not once per discovered link.
                self.write_output()

                if self.max_depth is not None and depth >= self.max_depth:
                    break

                next_level = set()

                for found in results:
                    for url in found:
                        if url not in queued and self.in_scope(url):
                            queued.add(url)
                            next_level.add(url)

                level = sorted(next_level)
                depth += 1

        finally:

            if executor:
                executor.shutdown(wait=True)

    def should_skip_visit(self, url):
        return url in self.done_urls or not self.in_scope(url)

    # --------------------------------------------------
    # OUTPUT
    # --------------------------------------------------

    def _safe_write(self, filepath, lines):

        temp_file = str(filepath) + ".tmp"

        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                f.writelines(lines)
                f.flush()
                os.fsync(f.fileno())

            os.replace(temp_file, filepath)

        except OSError as error:

            self.log(f"[!] Unable to write {filepath}: {error}")

            try:
                if os.path.exists(temp_file):
                    os.remove(temp_file)
            except OSError:
                pass

    def write_output(self):

        with self.lock:

            # Group endpoints by URL in one pass.
            by_url = defaultdict(list)

            for (method, url), params in self.endpoints.items():

                sources = self.endpoint_sources.get(
                    (method, url), set()
                )

                by_url[url].append((method, params, sources))

            all_urls = set(self.found_urls) | set(by_url)

            output_lines = []

            for url in sorted(all_urls, key=str.lower):

                entries = sorted(
                    by_url.get(url, []),
                    key=lambda entry: entry[0]
                )

                if not entries:
                    # Discovered but not associated with a request yet.
                    output_lines.append(f"GET {url}\n\n")
                    continue

                for method, params, sources in entries:

                    output_lines.append(f"{method} {url}\n")

                    if params:
                        output_lines.append(
                            "    Parameters: "
                            + ", ".join(sorted(params))
                            + "\n"
                        )

                    if sources:
                        output_lines.append(
                            "    Sources: "
                            + ", ".join(sorted(sources))
                            + "\n"
                        )

                    output_lines.append("\n")

            self._safe_write(self.output_file, output_lines)

            self._safe_write(
                self.paths_file,
                [
                    path + "\n"
                    for path in sorted(self.found_paths, key=str.lower)
                ]
            )

            self._safe_write(
                self.ips_file,
                [ip + "\n" for ip in sorted(self.found_ips)]
            )

    # --------------------------------------------------
    # RUN
    # --------------------------------------------------

    def run(self):

        depth_label = (
            "unlimited" if self.max_depth is None else self.max_depth
        )

        self.log("[*] WebCrawler")
        self.log(f"[*] Target: {self.target}")
        self.log(f"[*] Max depth: {depth_label}")
        self.log(f"[*] Dynamic: {self.dynamic}")
        self.log(f"[*] Threads: {self.threads}")
        self.log(f"[*] Max pages: {self.max_pages}")

        try:
            if self.dynamic:
                self.start_browser()

            self.crawl()

        finally:
            self.stop_browser()
            self.write_output()

        self.log("\n" + "=" * 60)
        self.log(f"[+] URLs discovered: {len(self.found_urls)}")
        self.log(f"[+] Endpoints (method + URL): {len(self.endpoints)}")
        self.log(f"[+] Potential paths: {len(self.found_paths)}")
        self.log(f"[+] Resources fetched: {len(self.done_urls)}")
        self.log(f"[+] Output: {self.output_file}")
        self.log("=" * 60)


def main():

    parser = argparse.ArgumentParser(
        description="HTTP and Dynamic Web Crawler"
    )

    parser.add_argument("url", help="Target URL")

    parser.add_argument(
        "-s", "--spider",
        action="store_true",
        help="Recursive crawl (unlimited depth)"
    )

    parser.add_argument(
        "-D", "--depth",
        type=int,
        default=None,
        help="Maximum depth: 0 = target only, 1 = target + what it "
             "references (default without -s), N = N levels"
    )

    parser.add_argument(
        "--dynamic",
        action="store_true",
        help="Enable Playwright browser mode (forces 1 thread)"
    )

    parser.add_argument("-v", "--verbose", action="store_true")

    parser.add_argument(
        "-d", "--delay",
        type=float,
        default=0.3,
        help="Delay in seconds after each resource, per thread"
    )

    parser.add_argument("-t", "--timeout", type=int, default=15)

    parser.add_argument(
        "-w", "--threads",
        type=int,
        default=1,
        help="Concurrent workers (ignored with --dynamic)"
    )

    parser.add_argument("--max-pages", type=int, default=1000)

    parser.add_argument("-x", "--proxy")

    parser.add_argument("-k", "--insecure", action="store_true")

    parser.add_argument(
        "-A", "--user-agent",
        default=DEFAULT_USER_AGENT
    )

    args = parser.parse_args()

    parsed = urlparse(args.url)

    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        parser.error("Invalid target URL")

    if args.depth is not None:
        max_depth = args.depth
    else:
        max_depth = None if args.spider else 1

    crawler = WebCrawler(
        target=args.url,
        max_depth=max_depth,
        dynamic=args.dynamic,
        verbose=args.verbose,
        delay=args.delay,
        timeout=args.timeout,
        proxy=args.proxy,
        insecure=args.insecure,
        user_agent=args.user_agent,
        max_pages=args.max_pages,
        threads=args.threads
    )

    crawler.run()


if __name__ == "__main__":
    main()
