# /// script
# dependencies = [
#   "beautifulsoup4",
#   "requests",
#   "click",
#   "loguru",
# ]
# ///

"""Website Link Checker Script.

This script crawls a website starting from a given URL and checks all internal
links for broken links (404s, 500s, etc.). It respects the same-domain constraint
to avoid crawling external sites and implements rate limiting to be respectful
to the target server.

This script was created with assistance from aider.chat (https://github.com/Aider-AI/aider/).
"""

import re
import sys
import time
from collections import defaultdict
from typing import Dict, List, Optional, Set
from urllib.parse import urljoin, urlparse

import click
import requests
from bs4 import BeautifulSoup
from loguru import logger

# Sentinel status codes for non-HTTP failures, stored in results dict
# so they appear in the final summary report alongside HTTP errors.
TIMEOUT_STATUS: int = -1
CONNECTION_ERROR_STATUS: int = -2
REQUEST_ERROR_STATUS: int = -3

# Human-readable labels for status codes used in the summary.
# Covers sentinel negative codes for network-level failures and common HTTP codes.
STATUS_LABELS: dict = {
    TIMEOUT_STATUS: "Timeout",
    CONNECTION_ERROR_STATUS: "Connection Error",
    REQUEST_ERROR_STATUS: "Request Error",
    200: "OK",
    201: "Created",
    204: "No Content",
    301: "Moved Permanently",
    302: "Found (Redirect)",
    304: "Not Modified",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    410: "Gone",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}

# Configure loguru to provide both console and file logging
# Remove default handler to configure our own
logger.remove()
# Console logging at INFO level for user feedback
logger.add(
    sink=sys.stderr,
    level="INFO",
    format="<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | <level>{message}</level>",
)
# File logging with rotation to maintain a history without unbounded growth
logger.add(
    sink="website_link_checker.log",
    rotation="10 MB",
    level="DEBUG",
    format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {message}",
)


class WebsiteLinkChecker:
    """A web crawler that checks for broken links on a website.

    This class implements a breadth-first search crawler that starts from a given
    URL and follows all internal links (same domain only). It tracks HTTP status
    codes for each URL visited and provides a summary at the end.

    Attributes
    ----------
    start_url : str
        The initial URL to begin crawling from.
    start_domain : str
        The domain extracted from start_url; used to limit crawling to same domain.
    allow_external : bool
        If True, also check external links (but don't crawl them).
    ignore_patterns : List[re.Pattern]
        Compiled regex patterns for URLs to ignore during crawling.
    visited_urls : Set[str]
        Set of URLs that have already been visited to avoid cycles.
    to_visit : List[str]
        Queue of URLs waiting to be crawled (FIFO order).
    last_request_time : Dict[str, float]
        Maps domain names to timestamps of last request for rate limiting.
    results : Dict[str, int]
        Maps URLs to their HTTP status codes for final reporting.
    url_parents : Dict[str, List[str]]
        Maps URLs to the list of pages where they were found, for better error reporting.
    user_agent : str
        The User-Agent string to send with HTTP requests.
    """

    def __init__(
        self,
        start_url: str,
        ignore_regexes: List[str],
        allow_external: bool = False,
        user_agent: str = "Mozilla/5.0 (X11; Linux x86_64; rv:122.0) Gecko/20100101 Firefox/122.0",
    ) -> None:
        """Initialize the link checker.

        Parameters
        ----------
        start_url : str
            The URL to start crawling from.
        ignore_regexes : List[str]
            List of regex pattern strings for URLs to ignore.
        allow_external : bool, optional
            If True, also check external links (but don't crawl them), by default False.
        user_agent : str, optional
            The User-Agent string to send with HTTP requests, by default a modern Firefox user agent.
        """
        self.start_url: str = start_url
        self.start_domain: str = self._extract_domain(url=start_url)
        self.allow_external: bool = allow_external
        self.user_agent: str = user_agent
        # Compile regex patterns once at initialization for performance
        self.ignore_patterns: List[re.Pattern] = [
            re.compile(pattern) for pattern in ignore_regexes
        ]
        self.visited_urls: Set[str] = set()
        self.to_visit: List[str] = [start_url]
        # Rate limiting dictionary tracks last request time per domain
        # This allows crawling multiple domains in parallel while respecting per-domain limits
        self.last_request_time: Dict[str, float] = {}
        self.results: Dict[str, int] = {}
        # Track all pages where each URL was found for better error reporting
        # Using defaultdict to automatically initialize empty lists for new URLs
        self.url_parents: Dict[str, List[str]] = defaultdict(list)
        self.url_parents[start_url].append("Starting URL")

        logger.info(f"Initialized link checker for domain: {self.start_domain}")
        if allow_external:
            logger.info("External link checking enabled")
        if ignore_regexes:
            logger.info(f"Ignoring URLs matching patterns: {ignore_regexes}")

    def _extract_domain(self, url: str) -> str:
        """Extract the domain from a URL.

        This uses urlparse to extract the network location (netloc) which includes
        the domain and port, providing consistent domain comparison.

        Parameters
        ----------
        url : str
            The URL to extract the domain from.

        Returns
        -------
        str
            The domain (netloc) portion of the URL.
        """
        parsed = urlparse(url=url)
        return parsed.netloc

    def _should_ignore(self, url: str) -> bool:
        """Check if a URL should be ignored based on regex patterns.

        Parameters
        ----------
        url : str
            The URL to check against ignore patterns.

        Returns
        -------
        bool
            True if the URL matches any ignore pattern, False otherwise.
        """
        for pattern in self.ignore_patterns:
            if pattern.search(string=url):
                logger.debug(f"Ignoring URL due to pattern match: {url}")
                return True
        return False

    def _is_same_domain(self, url: str) -> bool:
        """Check if a URL belongs to the same domain as the start URL.

        This ensures the crawler stays within the target website and doesn't
        follow external links which could lead to unbounded crawling.

        Parameters
        ----------
        url : str
            The URL to check.

        Returns
        -------
        bool
            True if the URL's domain matches the start domain, False otherwise.
        """
        domain = self._extract_domain(url=url)
        return domain == self.start_domain

    def _normalize_url(self, url: str) -> Optional[str]:
        """Normalize a URL by removing fragments and validating scheme.

        Fragments (#section) point to the same page content, so we remove them
        to avoid treating them as separate URLs. We also validate that the URL
        uses http or https schemes.

        Parameters
        ----------
        url : str
            The URL to normalize.

        Returns
        -------
        Optional[str]
            The normalized URL, or None if the URL is invalid or uses an unsupported scheme.
        """
        parsed = urlparse(url=url)

        # Only handle HTTP/HTTPS URLs; ignore mailto:, javascript:, etc.
        if parsed.scheme not in ("http", "https"):
            return None

        # Remove fragment to treat #section links as the same URL
        # This prevents checking the same page multiple times
        normalized = parsed._replace(fragment="").geturl()
        return normalized

    def _wait_for_rate_limit(self, domain: str) -> None:
        """Implement rate limiting by waiting between requests to the same domain.

        This enforces a minimum 1-second delay between requests to the same domain
        to be respectful to the server and avoid overwhelming it with requests.

        Parameters
        ----------
        domain : str
            The domain to check rate limiting for.
        """
        if domain in self.last_request_time:
            elapsed = time.time() - self.last_request_time[domain]
            # Enforce minimum 1-second delay between requests to same domain
            if elapsed < 1.0:
                sleep_time = 1.0 - elapsed
                logger.debug(
                    f"Rate limiting: sleeping for {sleep_time:.2f}s before requesting {domain}"
                )
                time.sleep(sleep_time)

        # Update last request time for this domain
        self.last_request_time[domain] = time.time()

    def _fetch_url(self, url: str, parent_url: str) -> tuple[int, Optional[str]]:
        """Fetch a URL and return its HTTP status code and body content.

        This method handles the actual HTTP request with proper error handling,
        timeout, and rate limiting. It returns sentinel negative integers
        (TIMEOUT_STATUS, CONNECTION_ERROR_STATUS, REQUEST_ERROR_STATUS) paired with
        None content on failure, so all errors are recorded and appear in the final report.

        Parameters
        ----------
        url : str
            The URL to fetch.
        parent_url : str
            The URL of the page where this link was found, used for error reporting.

        Returns
        -------
        tuple[int, Optional[str]]
            A tuple of (status_code, html_content). status_code is the HTTP status
            or a sentinel negative code on failure. html_content is the response body
            text on success, or None on failure.
        """
        domain = self._extract_domain(url=url)
        self._wait_for_rate_limit(domain=domain)

        try:
            # Set timeout to avoid hanging on slow/unresponsive servers
            # Use custom user agent to identify the crawler
            headers = {"User-Agent": self.user_agent}
            response = requests.get(url=url, timeout=10, headers=headers)
            status_code = response.status_code

            # Handle 403 Forbidden and 429 Too Many Requests with retry after delay
            # Some servers return 403 for rate limiting or bot detection
            # 429 is the standard status code for rate limiting
            if status_code in (403, 429):
                logger.warning(f"✗ [{status_code}] {url} - Waiting 30s before retry...")
                time.sleep(30)
                logger.info(f"Retrying {url}")
                response = requests.get(url=url, timeout=10, headers=headers)
                status_code = response.status_code

            if status_code == 200:
                logger.info(f"✓ [{status_code}] {url}")
            else:
                label = STATUS_LABELS.get(status_code, str(status_code))
                logger.info(f"✗ [{label}] {url} (found on {parent_url})")
            # Return both status and body so callers can extract links without
            # a second HTTP request.
            return status_code, response.text

        except requests.exceptions.Timeout as e:
            logger.error(f"✗ [Timeout] {url}: {e}")
            return TIMEOUT_STATUS, None
        except requests.exceptions.ConnectionError as e:
            logger.error(f"✗ [Connection Error] {url}: {e}")
            return CONNECTION_ERROR_STATUS, None
        except requests.exceptions.RequestException as e:
            logger.error(f"✗ [Request Error] {url}: {e}")
            return REQUEST_ERROR_STATUS, None

    def _extract_links(self, url: str, html: str) -> List[str]:
        """Extract all links from HTML content.

        This parses the HTML and finds all anchor tags, then converts relative
        URLs to absolute URLs using the current page's URL as the base.

        Parameters
        ----------
        url : str
            The URL of the page (used as base for relative URLs).
        html : str
            The HTML content to parse.

        Returns
        -------
        List[str]
            List of absolute URLs found in the HTML.
        """
        soup = BeautifulSoup(markup=html, features="html.parser")
        links = []

        # Find all anchor tags with href attributes
        for link_tag in soup.find_all(name="a", href=True):
            href = link_tag["href"]
            # Convert relative URLs to absolute using urljoin
            # This handles cases like href="/about", href="contact.html", etc.
            absolute_url = urljoin(base=url, url=href)
            links.append(absolute_url)

        logger.debug(f"Extracted {len(links)} links from {url}")
        return links

    def run(self) -> None:
        """Run the link checker crawl.

        This is the main crawling loop that processes URLs from the queue until
        it's empty. It implements breadth-first search by appending newly discovered
        links to the end of the to_visit list.
        """
        logger.info(f"Starting crawl from {self.start_url}")

        while self.to_visit:
            # Pop from the front to implement breadth-first traversal
            url = self.to_visit.pop(0)

            # Skip if already visited to avoid cycles
            if url in self.visited_urls:
                continue

            # Skip if URL should be ignored based on patterns
            if self._should_ignore(url=url):
                continue

            # Determine if this is an external URL
            is_external = not self._is_same_domain(url=url)

            # If external and we're not allowing external checks, skip it
            if is_external and not self.allow_external:
                logger.debug(f"Skipping external URL: {url}")
                continue

            # Normalize URL to remove fragments and validate scheme
            normalized_url = self._normalize_url(url=url)
            if not normalized_url:
                logger.debug(f"Skipping invalid URL: {url}")
                continue

            # Check if normalized URL was already visited
            if normalized_url in self.visited_urls:
                continue

            # Mark as visited before fetching to handle concurrent/parallel scenarios
            self.visited_urls.add(normalized_url)

            # Fetch the URL and record its status code.
            # _fetch_url returns (status_code, html_content) so we reuse the
            # already-fetched body for link extraction, avoiding a second HTTP request.
            parent_url = (
                self.url_parents[normalized_url][0]
                if normalized_url in self.url_parents
                else "Unknown"
            )
            status_code, html_content = self._fetch_url(
                url=normalized_url, parent_url=parent_url
            )
            # Always store the result, including sentinel error codes, so failures
            # appear in the final summary report.
            self.results[normalized_url] = status_code

            # Only extract links from successful responses on same-domain pages.
            # For external links we just check their status but don't crawl them,
            # avoiding unbounded crawling while still detecting stale external links.
            if status_code == 200 and not is_external and html_content:
                try:
                    links = self._extract_links(
                        url=normalized_url, html=html_content
                    )

                    # Add newly discovered links to the queue
                    for link in links:
                        # Track all pages where this URL appears
                        if normalized_url not in self.url_parents[link]:
                            self.url_parents[link].append(normalized_url)

                        if (
                            link not in self.visited_urls
                            and link not in self.to_visit
                        ):
                            self.to_visit.append(link)
                except Exception as e:
                    logger.error(
                        f"Error extracting links from {normalized_url}: {e}"
                    )

        # Retry failed URLs one last time before generating the report.
        # This includes HTTP errors (>=400) and sentinel negative codes for
        # network-level failures (timeout, connection error, etc.).
        failed_urls = [
            url for url, status in self.results.items() if status < 0 or status >= 400
        ]

        if failed_urls:
            logger.info(f"Retrying {len(failed_urls)} failed URLs one last time...")
            for url in failed_urls:
                parent_url = (
                    self.url_parents[url][0] if url in self.url_parents else "Unknown"
                )
                logger.info(f"Retry attempt: {url}")
                status_code, _ = self._fetch_url(url=url, parent_url=parent_url)
                # Update the result with the retried status code
                self.results[url] = status_code
            logger.info("Retry pass completed")

        logger.info("Crawl completed")

    def print_summary(self) -> None:
        """Print a summary of the crawl results.

        This groups URLs by their HTTP status code and provides counts for each,
        making it easy to identify how many broken links were found.
        """
        logger.info("=" * 60)
        logger.info("CRAWL SUMMARY")
        logger.info("=" * 60)

        # Group results by status code for easier analysis
        status_groups: Dict[int, List[str]] = {}
        for url, status_code in self.results.items():
            if status_code not in status_groups:
                status_groups[status_code] = []
            status_groups[status_code].append(url)

        logger.info(f"Total URLs checked: {len(self.results)}")
        logger.info("")

        # Sort by status code for consistent output; negative sentinels sort first
        for status_code in sorted(status_groups.keys()):
            urls = status_groups[status_code]
            print()
            # Use human-readable label for sentinel codes, numeric code otherwise
            label = STATUS_LABELS.get(status_code, str(status_code))
            logger.info(f"Status {label}: {len(urls)} URLs")

            # Show individual URLs for all non-200 statuses: redirects (3xx),
            # client/server errors (4xx/5xx), and sentinel negative codes for
            # network-level failures (timeout, connection error, etc.).
            if status_code != 200:
                for url in urls:
                    logger.info(f"  - {url}")
                    # Show all pages where this broken link was found
                    if url in self.url_parents:
                        parents = self.url_parents[url]
                        logger.info(f"    Found on {len(parents)} page(s):")
                        for parent in parents:
                            logger.info(f"      * {parent}")

        logger.info("=" * 60)


@click.command()
@click.option("--url", required=True, help="Starting URL to check")
@click.option(
    "--ignore-regex",
    multiple=True,
    help="Regex patterns to ignore URLs (can be specified multiple times)",
)
@click.option(
    "--allow-external",
    is_flag=True,
    help="Also check external links (but don't crawl them)",
)
@click.option(
    "--user-agent",
    default="Mozilla/5.0 (X11; Linux x86_64; rv:122.0) Gecko/20100101 Firefox/122.0",
    help="User-Agent string to send with requests",
)
def main(url: str, ignore_regex: tuple, allow_external: bool, user_agent: str) -> None:
    """Check a website for broken links.

    This tool crawls a website starting from the given URL and checks all internal
    links for broken links. It only follows links within the same domain.

    Parameters
    ----------
    url : str
        The starting URL to begin crawling from.
    ignore_regex : tuple
        Tuple of regex pattern strings for URLs to ignore during crawling.
    allow_external : bool
        If True, also check external links (but don't crawl them).
    user_agent : str
        The User-Agent string to send with HTTP requests.
    """
    # Convert tuple to list for easier handling
    ignore_patterns = list(ignore_regex)

    checker = WebsiteLinkChecker(
        start_url=url,
        ignore_regexes=ignore_patterns,
        allow_external=allow_external,
        user_agent=user_agent,
    )
    checker.run()
    checker.print_summary()


if __name__ == "__main__":
    main()
