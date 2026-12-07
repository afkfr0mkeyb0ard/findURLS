#!/usr/bin/env python3

import argparse
import re
import sys
import time
import os
import threading
import requests

from pathlib import Path
from collections import deque
from urllib.parse import (
    urlparse,
    urljoin,
    urlunparse,
    parse_qsl
)
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter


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

TEXT_TYPES = (
    "text/",
    "application/javascript",
    "application/x-javascript",
    "application/json",
    "application/xml"
)


def log(message):
    with PRINT_LOCK:
        print(message)


# ============================================================
# CRAWLER
# ============================================================

class WebCrawler:

    def __init__(
        self,
        target,
        spider=False,
        verbose=False,
        delay=0.3,
        timeout=15,
        proxy=None,
        insecure=False,
        user_agent=DEFAULT_USER_AGENT,
        max_pages=1000
    ):

        self.target = target
        self.spider = spider
        self.verbose = verbose
        self.delay = delay
        self.timeout = timeout
        self.max_pages = max_pages

        self.parsed_target = urlparse(target)

        self.domain = self.parsed_target.hostname
        self.origin = (
            self.parsed_target.scheme,
            self.parsed_target.hostname,
            self.parsed_target.port
        )

        self.session = requests.Session()
        self.session.trust_env = False

        self.session.headers.update({
            "User-Agent": user_agent
        })

        self.session.verify = not insecure

        if proxy:
            self.session.proxies = {
                "http": proxy,
                "https": proxy
            }

        adapter = HTTPAdapter(
            pool_connections=5,
            pool_maxsize=5,
            max_retries=0
        )

        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

        self.queue = deque()
        self.queued = set()
        self.visited = set()

        self.found_urls = set()
        self.found_js = set()
        self.found_ips = set()

        # Endpoint structure:
        #
        # endpoint = {
        #     "method": GET / POST / UNKNOWN,
        #     "url": endpoint URL,
        #     "params": set(),
        #     "sources": set()
        # }

        self.endpoints = {}

        self.script_dir = Path.cwd()

        self.output_dir = (
            self.script_dir / self.domain
        )

        self.output_dir.mkdir(
            parents=True,
            exist_ok=True
        )

        timestamp = str(int(time.time()))

        self.output_urls = (
            self.output_dir /
            f"urls_{timestamp}.txt"
        )

        self.output_js = (
            self.output_dir /
            f"javascript_{timestamp}.txt"
        )

        self.output_endpoints = (
            self.output_dir /
            f"endpoints_{timestamp}.txt"
        )

        self.output_ips = (
            self.output_dir /
            f"ips_{timestamp}.txt"
        )

    # ========================================================
    # URL MANAGEMENT
    # ========================================================

    def normalize_url(self, url, current_url):

        if not url:
            return None

        url = url.strip()
        url = url.replace("&amp;", "&")
        url = url.replace("\\/", "/")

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

            result = urljoin(current_url, url)

            parsed = urlparse(result)

            if parsed.scheme not in ("http", "https"):
                return None

            if not parsed.hostname:
                return None

            # Remove fragments, preserving query parameters.

            result = urlunparse((
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                parsed.params,
                parsed.query,
                ""
            ))

            return result

        except Exception:
            return None

    def is_same_origin(self, url):

        parsed = urlparse(url)

        return (
            parsed.scheme,
            parsed.hostname,
            parsed.port
        ) == self.origin

    def is_skippable(self, url):

        extension = Path(
            urlparse(url).path
        ).suffix.lower()

        return extension in SKIP_EXTENSIONS

    # ========================================================
    # ENDPOINT MANAGEMENT
    # ========================================================

    def add_endpoint(
        self,
        url,
        method="GET",
        params=None,
        source="unknown"
    ):

        parsed = urlparse(url)

        endpoint_url = urlunparse((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            "",
            ""
        ))

        key = (method.upper(), endpoint_url)

        if key not in self.endpoints:

            self.endpoints[key] = {
                "method": method.upper(),
                "url": endpoint_url,
                "params": set(),
                "sources": set()
            }

        endpoint = self.endpoints[key]

        if params:
            endpoint["params"].update(params)

        endpoint["sources"].add(source)

        # Extract GET parameters from the URL.

        if method.upper() == "GET":

            query_params = parse_qsl(
                parsed.query,
                keep_blank_values=True
            )

            for name, value in query_params:
                endpoint["params"].add(name)

    # ========================================================
    # DISCOVER URL
    # ========================================================

    def discover_url(
        self,
        url,
        source="unknown",
        method="GET",
        params=None
    ):

        normalized = self.normalize_url(
            url,
            self.target
        )

        if not normalized:
            return

        if not self.is_same_origin(normalized):
            return

        self.found_urls.add(normalized)

        self.add_endpoint(
            normalized,
            method,
            params,
            source
        )

        if normalized.lower().endswith(
            (".js", ".mjs")
        ):
            self.found_js.add(normalized)

        if self.verbose:
            log(f"[URL] {normalized}")

        extension = Path(
            urlparse(normalized).path
        ).suffix.lower()

        # Always fetch discovered JS and CSS resources.
        # Other pages are recursively fetched in Spider mode.

        should_fetch = (
            extension in (".js", ".mjs", ".css")
            or (
                self.spider
                and not self.is_skippable(normalized)
            )
        )

        if (
            should_fetch
            and normalized not in self.visited
            and normalized not in self.queued
        ):

            if len(self.visited) + len(self.queued) < self.max_pages:
                self.queue.append(normalized)
                self.queued.add(normalized)

    # ========================================================
    # HTTP REQUEST
    # ========================================================

    def request(self, url):

        try:

            response = self.session.get(
                url,
                timeout=self.timeout,
                allow_redirects=True,
                stream=True
            )

            # Do not download unlimited response bodies.

            max_size = 5 * 1024 * 1024

            content_length = response.headers.get(
                "Content-Length"
            )

            if content_length:
                if int(content_length) > max_size:
                    log(f"[!] Response too large: {url}")
                    response.close()
                    return None

            content = bytearray()

            for chunk in response.iter_content(16384):

                content.extend(chunk)

                if len(content) > max_size:
                    log(f"[!] Response too large: {url}")
                    response.close()
                    return None

            response._content = bytes(content)

            response.close()

            return response

        except requests.RequestException as error:

            log(f"[-] Request error: {url}")
            log(f"    {error}")

            return None

    # ========================================================
    # HTML PARSER
    # ========================================================

    def parse_html(self, content, current_url):

        soup = BeautifulSoup(
            content,
            "html.parser"
        )

        # Standard links and resources.

        attributes = [
            ("a", "href"),
            ("link", "href"),
            ("script", "src"),
            ("iframe", "src"),
            ("frame", "src"),
            ("img", "src"),
            ("source", "src"),
            ("video", "src"),
            ("audio", "src"),
            ("object", "data"),
            ("embed", "src")
        ]

        for tag_name, attribute in attributes:

            for tag in soup.find_all(tag_name):

                value = tag.get(attribute)

                if value:

                    self.discover_url(
                        value,
                        source="html"
                    )

        # Forms: observe GET and POST parameters.
        # Forms are NOT submitted.

        for form in soup.find_all("form"):

            action = form.get("action") or current_url

            method = form.get(
                "method",
                "GET"
            ).upper()

            if method not in ("GET", "POST"):
                continue

            form_url = self.normalize_url(
                action,
                current_url
            )

            if not form_url:
                continue

            if not self.is_same_origin(form_url):
                continue

            params = set()

            for field in form.find_all([
                "input",
                "select",
                "textarea",
                "button"
            ]):

                name = field.get("name")

                if not name:
                    continue

                # Ignore disabled fields and submit controls.
                if field.has_attr("disabled"):
                    continue

                field_type = field.get(
                    "type",
                    ""
                ).lower()

                if field_type in (
                    "submit",
                    "button",
                    "reset",
                    "image",
                    "file"
                ):
                    continue

                params.add(name)

            self.add_endpoint(
                form_url,
                method=method,
                params=params,
                source="html_form"
            )

            self.found_urls.add(form_url)

            log(
                f"[FORM] {method} {form_url} "
                f"({len(params)} parameter(s))"
            )

    # ========================================================
    # JAVASCRIPT PARSER
    # ========================================================

    def parse_javascript(self, content, current_url):

        patterns = [

            # import ... from "..."
            r'''import\s+.*?\s+from\s*["']([^"']+)["']''',

            # import("...")
            r'''import\s*\(\s*["']([^"']+)["']\s*\)''',

            # export ... from "..."
            r'''export\s+.*?\s+from\s*["']([^"']+)["']''',

            # fetch("...")
            r'''fetch\s*\(\s*["']([^"']+)["']''',

            # axios.get("...")
            r'''axios\.(?:get|post|put|delete|patch)\s*\(\s*["']([^"']+)["']''',

            # XHR open("GET", "...")
            r'''\.open\s*\(\s*["'](?:GET|POST|PUT|DELETE|PATCH)["']\s*,\s*["']([^"']+)["']''',

            # Absolute HTTP URLs.
            r'''["']((?:https?:)?//[^"']+)["']''',

            # Relative API paths.
            r'''["']((?:/|\./|\.\./)[^"']+)["']'''
        ]

        discovered = set()

        for pattern in patterns:

            matches = re.findall(
                pattern,
                content,
                re.IGNORECASE
            )

            for match in matches:

                url = self.normalize_url(
                    match,
                    current_url
                )

                if not url:
                    continue

                if not self.is_same_origin(url):
                    continue

                discovered.add(url)

        for url in discovered:

            # Static JS routes are not automatically assumed
            # to use GET or POST.

            self.discover_url(
                url,
                source="javascript",
                method="UNKNOWN"
            )

    # ========================================================
    # CSS PARSER
    # ========================================================

    def parse_css(self, content, current_url):

        patterns = [

            r'''url\(\s*["']?([^)"']+)["']?\s*\)''',

            r'''@import\s+["']([^"']+)["']'''
        ]

        for pattern in patterns:

            for match in re.findall(
                pattern,
                content,
                re.IGNORECASE
            ):

                self.discover_url(
                    match,
                    source="css"
                )

    # ========================================================
    # IP EXTRACTION
    # ========================================================

    def extract_ips(self, content):

        pattern = (
            r'(?<![\d.])'
            r'(?:\d{1,3}\.){3}\d{1,3}'
            r'(?![\d.])'
        )

        import ipaddress

        for ip in re.findall(pattern, content):

            try:
                ipaddress.ip_address(ip)
                self.found_ips.add(ip)

            except ValueError:
                pass

    # ========================================================
    # CONTENT PROCESSING
    # ========================================================

    def process_response(self, response):

        current_url = response.url

        if not self.is_same_origin(current_url):
            return

        content_type = response.headers.get(
            "Content-Type",
            ""
        ).lower()

        content = response.text

        self.extract_ips(content)

        parsed_path = urlparse(
            current_url
        ).path.lower()

        # Explicit extension detection.

        if parsed_path.endswith((".js", ".mjs")):

            self.parse_javascript(
                content,
                current_url
            )

            return

        if parsed_path.endswith(".css"):

            self.parse_css(
                content,
                current_url
            )

            return

        # Content-Type detection.

        if (
            "javascript" in content_type
            or "ecmascript" in content_type
        ):

            self.parse_javascript(
                content,
                current_url
            )

        elif "text/css" in content_type:

            self.parse_css(
                content,
                current_url
            )

        elif (
            "html" in content_type
            or not content_type
        ):

            self.parse_html(
                content,
                current_url
            )

    # ========================================================
    # OUTPUT
    # ========================================================

    def write_output(self):

        # All discovered URLs.

        with open(
            self.output_urls,
            "w",
            encoding="utf-8"
        ) as file:

            for url in sorted(self.found_urls):
                file.write(url + "\n")

        # JavaScript files.

        with open(
            self.output_js,
            "w",
            encoding="utf-8"
        ) as file:

            for url in sorted(self.found_js):
                file.write(url + "\n")

        # Raw endpoint inventory.

        with open(
            self.output_endpoints,
            "w",
            encoding="utf-8"
        ) as file:

            for key in sorted(self.endpoints):

                endpoint = self.endpoints[key]

                file.write(
                    f"{endpoint['method']} "
                    f"{endpoint['url']}\n"
                )

                if endpoint["params"]:

                    file.write(
                        "    Parameters: "
                        + ", ".join(
                            sorted(endpoint["params"])
                        )
                        + "\n"
                    )

                if endpoint["sources"]:

                    file.write(
                        "    Sources: "
                        + ", ".join(
                            sorted(endpoint["sources"])
                        )
                        + "\n"
                    )

                file.write("\n")

        # Potential IPs.

        with open(
            self.output_ips,
            "w",
            encoding="utf-8"
        ) as file:

            for ip in sorted(self.found_ips):
                file.write(ip + "\n")

    # ========================================================
    # MAIN LOOP
    # ========================================================

    def run(self):

        log("[*] Web Endpoint Discovery")
        log(f"[*] Target: {self.target}")
        log(f"[*] Spider: {self.spider}")
        log(f"[*] Delay: {self.delay}s")
        log(f"[*] Maximum pages: {self.max_pages}")

        log("-" * 60)

        self.discover_url(
            self.target,
            source="target"
        )

        # Initial target is always scanned.

        while self.queue:

            url = self.queue.popleft()
            self.queued.discard(url)

            if url in self.visited:
                continue

            if len(self.visited) >= self.max_pages:
                log("[!] Maximum page limit reached")
                break

            self.visited.add(url)

            if self.delay:
                time.sleep(self.delay)

            log("")
            log(f"[+] Scanning: {url}")

            response = self.request(url)

            if response is None:
                continue

            log(
                f"[HTTP] {response.status_code} "
                f"{response.url}"
            )

            self.process_response(response)

            # Save progressively.

            self.write_output()

        self.write_output()

        log("")
        log("=" * 60)
        log("[+] SCAN COMPLETED")
        log("=" * 60)

        log(f"[+] URLs discovered: {len(self.found_urls)}")
        log(f"[+] JS files: {len(self.found_js)}")
        log(f"[+] Endpoints: {len(self.endpoints)}")
        log(f"[+] IPs: {len(self.found_ips)}")
        log("")
        log(f"[+] URLs: {self.output_urls}")
        log(f"[+] JavaScript: {self.output_js}")
        log(f"[+] Endpoints: {self.output_endpoints}")
        log(f"[+] IPs: {self.output_ips}")


# ============================================================
# ARGUMENTS
# ============================================================

def main():

    parser = argparse.ArgumentParser(
        description="Web URL, Endpoint and Parameter Discovery"
    )

    parser.add_argument(
        "url",
        help="Target URL (authorized testing only)"
    )

    parser.add_argument(
        "-s",
        "--spider",
        action="store_true",
        help="Recursively crawl internal pages"
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Display discovered URLs"
    )

    parser.add_argument(
        "-d",
        "--delay",
        type=float,
        default=0.3,
        help="Delay between requests (default: 0.3)"
    )

    parser.add_argument(
        "-t",
        "--timeout",
        type=int,
        default=15,
        help="HTTP timeout (default: 15)"
    )

    parser.add_argument(
        "-x",
        "--proxy",
        help="HTTP proxy (Burp/ZAP)"
    )

    parser.add_argument(
        "-k",
        "--insecure",
        action="store_true",
        help="Disable TLS verification"
    )

    parser.add_argument(
        "-A",
        "--user-agent",
        default=DEFAULT_USER_AGENT,
        help="Custom User-Agent"
    )

    parser.add_argument(
        "--max-pages",
        type=int,
        default=1000,
        help="Maximum number of fetched resources"
    )

    args = parser.parse_args()

    parsed = urlparse(args.url)

    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
    ):
        parser.error("Invalid target URL")

    if args.delay < 0:
        parser.error("Delay cannot be negative")

    if args.timeout <= 0 or args.max_pages <= 0:
        parser.error("Timeout and max-pages must be positive")

    crawler = WebCrawler(
        target=args.url,
        spider=args.spider,
        verbose=args.verbose,
        delay=args.delay,
        timeout=args.timeout,
        proxy=args.proxy,
        insecure=args.insecure,
        user_agent=args.user_agent,
        max_pages=args.max_pages
    )

    try:

        crawler.run()

    except KeyboardInterrupt:

        print("\n[!] Scan interrupted")

        crawler.write_output()

        print("[+] Partial results saved")

    finally:

        crawler.session.close()


if __name__ == "__main__":
    main()
