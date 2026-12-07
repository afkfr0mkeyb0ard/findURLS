#!/usr/bin/env python3

import argparse
import os 
import re 
import sys 
import time 
import threading 
import ipaddress

from pathlib import Path 
from collections import defaultdict 
from urllib.parse import ( urljoin, urlparse, urldefrag, parse_qsl, unquote )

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

JS_EXTENSIONS = {".js", ".mjs"}

STATIC_ATTRIBUTES = [ "href", "src", "action", "data", "poster", "formaction", "cite", "background" ]



# ============================================================
# CRAWLER
# ============================================================

class WebCrawler:

    def __init__(
        self,
        target,
        spider=False,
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
        self.spider = spider
        self.dynamic = dynamic
        self.verbose = verbose

        self.delay = delay
        self.timeout = timeout
        self.max_pages = max_pages
        self.threads = max(1, threads)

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

        self.base_path = (
            Path.cwd() / self.domain
        )

        self.base_path.mkdir(
            parents=True,
            exist_ok=True
        )

        self.target_url = target.rstrip("/") + (
            "/" if urlparse(target).path == "" else ""
        )

        parsed = urlparse(target)

        self.root_url = (
            f"{parsed.scheme}://{parsed.netloc}/"
        )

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

        self.lock = threading.Lock()

        self.found_urls = set()
        self.done_urls = set()

        self.found_js = set()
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
    # URL HELPERS
    # --------------------------------------------------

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
            # Absolute paths must always resolve from the
            # application root, not from the current directory.

            if url.startswith("/") and not url.startswith("//"):

                resolved = urljoin(self.root_url, url)

            else:

                # Relative paths resolve from the current page.
                base = base_url or self.base_url

                resolved = urljoin(base, url)

            # Remove fragments.
            resolved, _ = urldefrag(resolved)

            parsed = urlparse(resolved)

            if parsed.scheme not in ("http", "https"):
                return None

            if not parsed.hostname:
                return None

            # Normalize hostname comparison.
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

    def should_skip(self, url):

        extension = Path(
            urlparse(url).path
        ).suffix.lower()

        return extension in SKIP_EXTENSIONS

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

        if not url or not self.is_same_origin(url):
            return

        method = method.upper()
        parsed = urlparse(url)

        key = (method, url)

        with self.lock:

            # Extract GET parameters from URL
            for name, value in parse_qsl(
                parsed.query,
                keep_blank_values=True
            ):
                self.endpoints[key].add(name)

            # Add discovered parameters
            if params:
                self.endpoints[key].update(
                    str(p) for p in params
                )

            # Record discovery source
            self.endpoint_sources[key].add(source)

            # Keep URL in global inventory
            self.found_urls.add(url)

        # Persist immediately
        self.write_output()


    # --------------------------------------------------
    # HTTP REQUEST
    # --------------------------------------------------

    def make_request(self, url):

        try:

            response = self.session.get(
                url,
                timeout=self.timeout,
                allow_redirects=True
            )

            for redirect in response.history:
                self.add_endpoint(
                    redirect.url,
                    method="GET",
                    source="redirect"
                )

            final_url = self.normalize_url(
                response.url
            )

            if final_url:
                self.add_endpoint(
                    final_url,
                    method="GET",
                    source="http"
                )

            self.write_output()

            return response

        except requests.RequestException as error:
            self.write_output()
            self.log(
                f"[!] Request error: {url} ({error})"
            )

            return None

    # --------------------------------------------------
    # HTML PARSING
    # --------------------------------------------------

    def parse_html(self, content, current_url):

        if not content:
            return

        soup = BeautifulSoup(
            content,
            "html.parser"
        )

        # Extract links and resources.

        for tag in soup.find_all(True):

            for attribute in STATIC_ATTRIBUTES:

                value = tag.get(attribute)

                if not value:
                    continue

                url = self.normalize_url(
                    value,
                    current_url
                )

                if not url:
                    continue

                self.add_endpoint(
                    url,
                    method="GET",
                    source="html"
                )

                if Path(
                    urlparse(url).path
                ).suffix.lower() in JS_EXTENSIONS:

                    self.found_js.add(url)

        # Extract form parameter names without submitting forms.

        for form in soup.find_all("form"):

            action = form.get("action") or current_url

            method = form.get("method", "GET").upper()

            if method not in ("GET", "POST"):
                continue

            action_url = self.normalize_url(
                action,
                current_url
            )

            if not action_url:
                continue

            names = set()

            for element in form.find_all(
                ["input", "select", "textarea", "button"]
            ):

                name = element.get("name")

                if name:
                    names.add(name)

            self.add_endpoint(
                action_url,
                method=method,
                params=names,
                source="html_form"
            )

        # Extract potential URLs from inline scripts.

        for script in soup.find_all("script"):

            script_content = script.string

            if not script_content:
                continue

            self.parse_javascript(
                script_content,
                current_url
            )
        self.write_output()


    # --------------------------------------------------
    # JAVASCRIPT ANALYSIS
    # --------------------------------------------------

    def parse_javascript(self, content, current_url):

        if not content:
            return

        patterns = [
            r"""["'](https?://[^"' ]+)["']""",
            r"""["'](/[^"' ]+)["']""",
            r"""(?:fetch|axios\.get|axios\.post)\s*\(\s*["']([^"']+)""",
            r"""(?:url|endpoint|baseURL)\s*[:=]\s*["']([^"']+)""",
            r"""import\s*\(\s*["']([^"']+\.m?js)"""
        ]

        for pattern in patterns:

            for match in re.findall(
                pattern,
                content,
                re.IGNORECASE
            ):

                url = self.normalize_url(
                    match,
                    current_url
                )

                if url and self.is_same_origin(url):

                    self.add_endpoint(
                        url,
                        method="GET",
                        source="javascript"
                    )

                    if urlparse(url).path.lower().endswith(
                        (".js", ".mjs")
                    ):
                        self.found_js.add(url)

        self.write_output()


    # --------------------------------------------------
    # JS FILE DOWNLOAD AND SCAN
    # --------------------------------------------------

    def scan_js_files(self):

        pending = list(self.found_js)

        scanned = set()

        while pending:

            url = pending.pop(0)

            if url in scanned:
                continue

            if not self.is_same_origin(url):
                continue

            scanned.add(url)

            self.log(f"[JS] Scanning {url}")

            response = self.make_request(url)

            if not response:
                continue

            if response.status_code != 200:
                continue

            content_type = response.headers.get(
                "content-type", ""
            ).lower()

            if (
                "javascript" not in content_type
                and "text/plain" not in content_type
                and not urlparse(url).path.lower().endswith(
                    (".js", ".mjs")
                )
            ):
                continue

            self.parse_javascript(
                response.text,
                url
            )

            self.write_output()

            for discovered in self.found_js:

                if discovered not in scanned:
                    pending.append(discovered)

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
                    self.found_ips.add(candidate)

            except ValueError:
                continue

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

        self.browser = (
            self.playwright.chromium.launch(
                **launch_options
            )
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

        url = self.normalize_url(request.url)

        if not url or not self.is_same_origin(url):
            return

        method = request.method.upper()

        if method not in (
            "GET",
            "POST",
            "PUT",
            "PATCH",
            "DELETE"
        ):
            return

        params = set()

        parsed = urlparse(url)

        for name, value in parse_qsl(
            parsed.query,
            keep_blank_values=True
        ):
            params.add(name)

        body = request.post_data

        content_type = request.headers.get(
            "content-type", ""
        ).lower()

        if body and method in ("POST", "PUT", "PATCH"):

            if (
                "application/x-www-form-urlencoded"
                in content_type
            ):

                for name, value in parse_qsl(
                    body,
                    keep_blank_values=True
                ):
                    params.add(name)

            elif "multipart/form-data" in content_type:

                for match in re.findall(
                    r'name="([^"]+)"',
                    body
                ):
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

                    import json

                    extract_keys(json.loads(body))

                except (ValueError, TypeError):
                    pass

        self.add_endpoint(
            url,
            method=method,
            params=params,
            source="browser_network"
        )

        path = parsed.path.lower()

        if path.endswith((".js", ".mjs")):
            self.found_js.add(url)

        if self.verbose:
            self.log(
                f"[DYNAMIC] {method} {url}"
            )

        self.write_output()

    def dynamic_visit(self, url):

        if not self.page:
            return

        if not self.is_same_origin(url):
            return

        try:

            self.log(
                f"[BROWSER] Visiting {url}"
            )

            self.page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.timeout * 1000
            )

            self.page.wait_for_timeout(
                1500
            )

            content = self.page.content()

            self.parse_html(
                content,
                self.page.url
            )

            self.add_endpoint(
                self.page.url,
                method="GET",
                source="browser_navigation"
            )

        except Exception as error:

            self.log(
                f"[!] Browser error: {error}"
            )

    def stop_browser(self):

        if self.browser:
            self.browser.close()

        if self.playwright:
            self.playwright.stop()

    # --------------------------------------------------
    # CRAWLER
    # --------------------------------------------------

    def crawl(self):

        queue = [self.target]

        while queue and len(self.done_urls) < self.max_pages:

            url = queue.pop(0)

            url = self.normalize_url(url)

            if not url:
                continue

            if url in self.done_urls:
                continue

            if not self.is_same_origin(url):
                continue

            if self.should_skip(url):
                continue

            self.done_urls.add(url)

            self.log(
                f"\n[+] Scanning {url}"
            )

            response = self.make_request(url)

            if not response:
                continue

            self.extract_ips(
                response.text
            )

            content_type = response.headers.get(
                "content-type", ""
            ).lower()

            if (
                "html" in content_type
                or not content_type
            ):

                self.parse_html(
                    response.text,
                    response.url
                )

            if self.dynamic:

                self.dynamic_visit(url)

            self.write_output()

            if self.delay:
                time.sleep(self.delay)

            if self.spider:

                for discovered in sorted(
                    self.found_urls
                ):

                    if (
                        discovered not in self.done_urls
                        and discovered not in queue
                        and self.is_same_origin(discovered)
                        and not self.should_skip(discovered)
                    ):

                        queue.append(discovered)

            else:
                break

        # Scan all discovered JS files.

        self.scan_js_files()

    # --------------------------------------------------
    # OUTPUT
    # --------------------------------------------------

    def write_output(self):

        with self.lock:

            def safe_write(filepath, lines):

                temp_file = str(filepath) + ".tmp"

                try:
                    with open(temp_file, "w", encoding="utf-8") as f:
                        f.writelines(lines)
                        f.flush()
                        os.fsync(f.fileno())

                    os.replace(temp_file, filepath)

                except OSError as error:

                    self.log(
                        f"[!] Unable to write {filepath}: {error}"
                    )

                    try:
                        if os.path.exists(temp_file):
                            os.remove(temp_file)
                    except OSError:
                        pass

            # --------------------------------------------------
            # ALL DISCOVERED URLS
            # --------------------------------------------------

            output_lines = []

            all_urls = set(self.found_urls)

            # Include every URL registered in endpoints,
            # whether scanned or not.

            for method, url in self.endpoints:
                all_urls.add(url)

            # Deduplicate and sort alphabetically (case-insensitive).

            for url in sorted(all_urls, key=str.lower):

                matching_endpoints = [
                    (method, endpoint_url)
                    for method, endpoint_url in self.endpoints
                    if endpoint_url == url
                ]

                if matching_endpoints:

                    for method, endpoint_url in sorted(matching_endpoints):

                        params = sorted(
                            self.endpoints[(method, endpoint_url)]
                        )

                        sources = sorted(
                            self.endpoint_sources[(method, endpoint_url)]
                        )

                        output_lines.append(
                            f"{method} {url}\n"
                        )

                        if params:
                            output_lines.append(
                                "    Parameters: "
                                + ", ".join(params)
                                + "\n"
                            )

                        if sources:
                            output_lines.append(
                                "    Sources: "
                                + ", ".join(sources)
                                + "\n"
                            )

                        output_lines.append("\n")

                else:

                    # URL discovered but not yet associated
                    # with an HTTP request.

                    output_lines.append(
                        f"GET {url}\n\n"
                    )

            safe_write(
                self.output_file,
                output_lines
            )

            # --------------------------------------------------
            # POTENTIAL PATHS
            # --------------------------------------------------

            safe_write(
                self.paths_file,
                [
                    path + "\n"
                    for path in sorted(
                        set(self.found_paths),
                        key=str.lower
                    )
                ]
            )

            # --------------------------------------------------
            # DISCOVERED IP ADDRESSES
            # --------------------------------------------------

            safe_write(
                self.ips_file,
                [
                    ip + "\n"
                    for ip in sorted(
                        set(self.found_ips)
                    )
                ]
            )


    # --------------------------------------------------
    # RUN
    # --------------------------------------------------

    def run(self):

        self.log("[*] WebCrawler")
        self.log(f"[*] Target: {self.target}")
        self.log(f"[*] Spider: {self.spider}")
        self.log(f"[*] Dynamic: {self.dynamic}")
        self.log(f"[*] Max pages: {self.max_pages}")

        try:

            if self.dynamic:
                self.start_browser()

            self.crawl()

        finally:

            self.stop_browser()

            self.write_output()

        self.log("\n" + "=" * 60)

        self.log(
            f"[+] URLs discovered: {len(self.endpoints)}"
        )

        self.log(
            f"[+] JavaScript files: {len(self.found_js)}"
        )

        self.log(
            f"[+] Pages visited: {len(self.done_urls)}"
        )

        self.log(
            f"[+] Output: {self.output_file}"
        )

        self.log("=" * 60)

def main():

    parser = argparse.ArgumentParser(
        description="HTTP and Dynamic Web Crawler"
    )

    parser.add_argument(
        "url",
        help="Target URL"
    )

    parser.add_argument(
        "-s",
        "--spider",
        action="store_true",
        help="Enable recursive crawling"
    )

    parser.add_argument(
        "--dynamic",
        action="store_true",
        help="Enable Playwright browser mode"
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true"
    )

    parser.add_argument(
        "-d",
        "--delay",
        type=float,
        default=0.3
    )

    parser.add_argument(
        "-t",
        "--timeout",
        type=int,
        default=15
    )

    parser.add_argument(
        "-w",
        "--threads",
        type=int,
        default=1
    )

    parser.add_argument(
        "--max-pages",
        type=int,
        default=1000
    )

    parser.add_argument(
        "-x",
        "--proxy"
    )

    parser.add_argument(
        "-k",
        "--insecure",
        action="store_true"
    )

    parser.add_argument(
        "-A",
        "--user-agent",
        default=DEFAULT_USER_AGENT
    )

    args = parser.parse_args()

    parsed = urlparse(args.url)

    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
    ):

        parser.error("Invalid target URL")

    crawler = WebCrawler(
        target=args.url,
        spider=args.spider,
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
