import re
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

REQUEST_TIMEOUT = 10
MAX_HTML_BYTES = 5 * 1024 * 1024  # 5 MB max per page
ALLOWED_JW_HOSTS = frozenset({"www.jw.org", "jw.org"})

MONTHS_ES = {
    1: "enero",
    2: "febrero",
    3: "marzo",
    4: "abril",
    5: "mayo",
    6: "junio",
    7: "julio",
    8: "agosto",
    9: "septiembre",
    10: "octubre",
    11: "noviembre",
    12: "diciembre",
}


def _is_jw_url(url: str) -> bool:
    """Valida que la URL pertenezca a jw.org sobre HTTPS."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in ALLOWED_JW_HOSTS


def _fetch_html(url: str, headers: dict, max_redirects: int = 5) -> str | None:
    """Descarga HTML de jw.org validando cada redirección, dominio HTTPS y límite de tamaño."""
    current_url = url
    for _ in range(max_redirects):
        if not _is_jw_url(current_url):
            return None

        with requests.get(
            current_url,
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            stream=True,
            allow_redirects=False,
        ) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location", "")
                if not location:
                    return None
                next_url = urljoin(current_url, location)
                if not _is_jw_url(next_url):
                    return None
                current_url = next_url
                continue

            if response.status_code != 200 or not _is_jw_url(response.url):
                return None

            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_HTML_BYTES:
                    return None
                chunks.append(chunk)

            ctype = (response.headers.get("Content-Type") or "").lower()
            encoding = response.encoding if ("charset=" in ctype and response.encoding) else "utf-8"
            return b"".join(chunks).decode(encoding, errors="replace")

    return None


def get_mwb_storage_name(reference_date):
    """
    Calculates the bimonthly workbook slug based on the provided reference date.
    """
    month = reference_date.month
    year = reference_date.year

    if month % 2 != 0:
        first_month = MONTHS_ES[month]
        second_month = MONTHS_ES[month + 1] if month < 12 else MONTHS_ES[1]
    else:
        first_month = MONTHS_ES[month - 1]
        second_month = MONTHS_ES[month]

    return f"{first_month}-{second_month}-{year}-mwb"


def get_weekly_range_storage_name(monday):
    """
    Gets the primary weekly range URL slug based on the Monday of the target week.
    Handles weeks within the same month, crossing months, and crossing years
    (e.g. '28-de-diciembre-de-2026-a-3-de-enero-de-2027').
    """
    sunday = monday + timedelta(days=6)
    m_month = MONTHS_ES[monday.month]
    s_month = MONTHS_ES[sunday.month]

    if monday.year != sunday.year:
        return f"{monday.day}-de-{m_month}-de-{monday.year}-a-{sunday.day}-de-{s_month}-de-{sunday.year}"
    if monday.month == sunday.month:
        return f"{monday.day}-a-{sunday.day}-de-{m_month}-de-{monday.year}"
    return f"{monday.day}-de-{m_month}-a-{sunday.day}-de-{s_month}-de-{monday.year}"


def _get_weekly_range_candidates(monday) -> list[str]:
    """
    Returns ordered slug candidates for matching a week's URL on jw.org,
    from most specific (including years) to fallback variants.
    """
    sunday = monday + timedelta(days=6)
    m_month = MONTHS_ES[monday.month]
    s_month = MONTHS_ES[sunday.month]

    candidates = [get_weekly_range_storage_name(monday)]

    if monday.year != sunday.year:
        candidates.extend([
            f"{monday.day}-de-{m_month}-de-{monday.year}-al-{sunday.day}-de-{s_month}-de-{sunday.year}",
            f"{monday.day}-de-{m_month}-a-{sunday.day}-de-{s_month}",
        ])
    elif monday.month == sunday.month:
        candidates.extend([
            f"{monday.day}-al-{sunday.day}-de-{m_month}-de-{monday.year}",
            f"{monday.day}-a-{sunday.day}-de-{m_month}",
        ])
    else:
        candidates.extend([
            f"{monday.day}-de-{m_month}-al-{sunday.day}-de-{s_month}-de-{monday.year}",
            f"{monday.day}-de-{m_month}-a-{sunday.day}-de-{s_month}",
        ])

    return candidates


def _find_week_link_in_soup(workbook_soup: BeautifulSoup, monday) -> str | None:
    """Finds the matching weekly schedule link inside a workbook HTML page."""
    candidates = _get_weekly_range_candidates(monday)
    links = workbook_soup.find_all("a", href=True)

    # 1. Match against URL slug with strict segment boundaries (case-insensitive)
    for slug in candidates:
        pattern = re.compile(rf"(?:^|[-/]){re.escape(slug)}(?:[-/]|$)", re.IGNORECASE)
        for link in links:
            href = link["href"]
            if pattern.search(href):
                candidate_url = urljoin("https://www.jw.org", href)
                if _is_jw_url(candidate_url):
                    return candidate_url

    # 2. Fallback: match against link text (e.g. "28 de diciembre de 2026 a 3 de enero de 2027")
    sunday = monday + timedelta(days=6)
    m_month = MONTHS_ES[monday.month]
    s_month = MONTHS_ES[sunday.month]
    if monday.year != sunday.year:
        text_pattern = re.compile(
            rf"\b{monday.day}\s+de\s+{m_month}(?:\s+de\s+{monday.year})?\s+al?\s+{sunday.day}\s+de\s+{s_month}(?:\s+de\s+{sunday.year})?\b",
            re.IGNORECASE,
        )
    elif monday.month == sunday.month:
        text_pattern = re.compile(
            rf"\b{monday.day}\s+al?\s+{sunday.day}\s+de\s+{m_month}\b",
            re.IGNORECASE,
        )
    else:
        text_pattern = re.compile(
            rf"\b{monday.day}\s+de\s+{m_month}\s+al?\s+{sunday.day}\s+de\s+{s_month}\b",
            re.IGNORECASE,
        )

    for link in links:
        href = link["href"]
        if "-mwb/" not in href.lower():
            continue
        link_text = " ".join(link.get_text().split())
        if text_pattern.search(link_text):
            candidate_url = urljoin("https://www.jw.org", href)
            if _is_jw_url(candidate_url):
                return candidate_url

    return None


def _resolve_workbook_urls(main_soup: BeautifulSoup | None, base_url: str, monday) -> list[str]:
    """
    Returns ordered candidate workbook URLs to search for the target week.
    Includes Monday's workbook first, and if Sunday falls in another bimonthly
    workbook (cross-month / cross-year boundary), includes Sunday's workbook too.
    """
    sunday = monday + timedelta(days=6)
    mwb_names = [get_mwb_storage_name(monday)]
    sunday_mwb = get_mwb_storage_name(sunday)
    if sunday_mwb not in mwb_names:
        mwb_names.append(sunday_mwb)

    urls: list[str] = []
    for mwb_name in mwb_names:
        found = None
        if main_soup is not None:
            for link in main_soup.find_all("a", href=True):
                if mwb_name.lower() in link["href"].lower():
                    candidate = urljoin("https://www.jw.org", link["href"])
                    if _is_jw_url(candidate):
                        found = candidate
                        break
        direct_url = urljoin(base_url, f"{mwb_name}/")
        for candidate in (found, direct_url):
            if candidate and _is_jw_url(candidate) and candidate not in urls:
                urls.append(candidate)

    return urls


def get_meeting_data(reference_date: datetime | None = None):
    """
    Scrapes the JW meeting schedule website, using hierarchical DOM navigation
    to pair assignment titles (h3) with their durations.
    """
    base_url = "https://www.jw.org/es/biblioteca/guia-actividades-reunion-testigos-jehova/"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    try:
        now = reference_date or datetime.now()
        monday = now - timedelta(days=now.weekday())

        # 1. Connect to the main page (best-effort; we also have direct workbook URLs)
        main_html = _fetch_html(base_url, headers)
        main_soup = BeautifulSoup(main_html, "html.parser") if main_html else None

        # 2. Search the relevant workbook(s) for the target week
        week_link = None
        for workbook_url in _resolve_workbook_urls(main_soup, base_url, monday):
            workbook_html = _fetch_html(workbook_url, headers)
            if not workbook_html:
                continue
            workbook_soup = BeautifulSoup(workbook_html, "html.parser")
            week_link = _find_week_link_in_soup(workbook_soup, monday)
            if week_link:
                break

        if not week_link:
            return None

        week_html = _fetch_html(week_link, headers)
        if not week_html:
            return None
        week_soup = BeautifulSoup(week_html, "html.parser")

        assignments = []
        time_pattern = re.compile(r"\((\d+)\s*min[s]?\.?\)", re.IGNORECASE)

        root = week_soup.find("article") or week_soup
        all_paragraphs = root.find_all("p")

        for p in all_paragraphs:
            p_text = " ".join(p.get_text().split())
            p_lower = p_text.lower()
            # En guías a partir de 2027, 'Palabras de introducción/conclusión' aparece en <p>;
            # Rahab ya inserta introducción (1 min) y conclusión (3 min) explícitamente.
            if "palabras de introducción" in p_lower or "palabras de conclusión" in p_lower:
                continue

            match = time_pattern.search(p_text)
            if match:
                duration = int(match.group(1))
                if duration <= 0:
                    continue

                # Search for the nearest h3 in the DOM tree (going upwards)
                title_element = p.find_previous("h3")
                title = title_element.get_text().strip() if title_element else "Untitled assignment"

                if title.lower().startswith("vida y ministerio cristianos"):
                    continue

                # Avoid duplicates if the same h3 has multiple time paragraphs
                if not any(a["title"] == title for a in assignments):
                    assignments.append({
                        "title": title,
                        "duration_mins": duration,
                    })

        return assignments

    except Exception as e:
        print(f"Scraping error: {e}")
        return None


if __name__ == "__main__":
    data = get_meeting_data()
    if data:
        for item in data:
            print(f"- {item['title']}: {item['duration_mins']} min")
