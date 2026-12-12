#!/usr/bin/env python3
"""
Starter scraper for European Solidarity Corps (ESC) volunteering opportunities
published on the European Youth Portal (https://youth.europa.eu).
"""

from __future__ import annotations

import argparse
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://youth.europa.eu"
LISTING_URL = f"{BASE_URL}/go-abroad/volunteering/opportunities_en"
HEADERS = {
    "User-Agent": "ESC-ShortTerm-Finder/1.0 (personal project; polite daily sync)",
    "Accept-Language": "en-US,en;q=0.9",
}

DATE_RANGE_RE = re.compile(
    r"From\s+(\d{2}/\d{2}/\d{4})\s+to\s+(\d{2}/\d{2}/\d{4})", re.IGNORECASE
)
DEADLINE_RE = re.compile(r"(\d{2}/\d{2}/\d{4})")
OPPORTUNITY_HREF_RE = re.compile(r"/solidarity/opportunity/(\d+)_en")


def parse_eu_date(date_str: str) -> datetime | None:
    try:
        return datetime.strptime(date_str.strip(), "%d/%m/%Y")
    except ValueError:
        return None


def make_basic_summary(text: str, max_chars: int = 280) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    cutoff = cleaned[:max_chars].rsplit(" ", 1)[0]
    return cutoff.rstrip(".,;:") + "..."


def extract_section_text(soup: BeautifulSoup, heading_keywords: list[str]) -> str:
    for tag in soup.find_all(["h2", "h3", "h4", "h5", "dt", "strong", "label"]):
        label = tag.get_text(" ", strip=True).lower()
        if any(kw in label for kw in heading_keywords):
            nxt = tag.find_next_sibling()
            if nxt:
                text = nxt.get_text(" ", strip=True)
                if text:
                    return text
            parent = tag.parent
            if parent:
                sibling_p = parent.find("p")
                if sibling_p:
                    return sibling_p.get_text(" ", strip=True)
    return ""


def discover_opportunity_urls(
    session: requests.Session, max_pages: int = 5, delay: float = 1.0
) -> list[str]:
    seen_ids: set[str] = set()
    urls: list[str] = []

    for page in range(max_pages):
        params = {"page": page} if page > 0 else None
        resp = session.get(LISTING_URL, params=params, headers=HEADERS, timeout=20)
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "html.parser")
        found_on_page = 0
        for a in soup.find_all("a", href=OPPORTUNITY_HREF_RE):
            href = a.get("href", "")
            match = OPPORTUNITY_HREF_RE.search(href)
            if not match:
                continue
            opp_id = match.group(1)
            if opp_id not in seen_ids:
                seen_ids.add(opp_id)
                urls.append(urljoin(BASE_URL, f"/solidarity/opportunity/{opp_id}_en"))
                found_on_page += 1

        print(f"[page {page}] discovered {found_on_page} new opportunities (total: {len(urls)})")
        if found_on_page == 0:
            break
        time.sleep(delay)

    return urls


def parse_opportunity_page(session: requests.Session, url: str) -> dict[str, Any] | None:
    resp = session.get(url, headers=HEADERS, timeout=20)
    if resp.status_code != 200:
        print(f"  ! Skipping {url} (HTTP {resp.status_code})")
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    full_text = soup.get_text("\n", strip=True)

    id_match = OPPORTUNITY_HREF_RE.search(url)
    opp_id = id_match.group(1) if id_match else url

    h1 = soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else f"Opportunity {opp_id}"

    dates_text = extract_section_text(soup, ["activity dates"]) or full_text
    date_match = DATE_RANGE_RE.search(dates_text)
    start_iso = ""
    end_iso = ""
    duration_days: int | None = None
    if date_match:
        start_dt = parse_eu_date(date_match.group(1))
        end_dt = parse_eu_date(date_match.group(2))
        if start_dt and end_dt:
            start_iso = start_dt.strftime("%Y-%m-%d")
            end_iso = end_dt.strftime("%Y-%m-%d")
            duration_days = max(1, (end_dt - start_dt).days + 1)

    activity_type_raw = extract_section_text(soup, ["activity type"])
    if "team" in activity_type_raw.lower():
        activity_type = "Volunteering teams"
    elif "individual" in activity_type_raw.lower():
        activity_type = "Individual volunteering"
    else:
        activity_type = activity_type_raw or "Volunteering"

    if activity_type == "Volunteering teams" or (duration_days is not None and duration_days <= 60):
        term = "short-term"
    elif duration_days is not None:
        term = "long-term"
    else:
        term = "unknown"

    location = extract_section_text(soup, ["activity location"])
    host_country = location.split(",")[-1].strip() if "," in location else location

    countries_raw = extract_section_text(soup, ["looking for participants from"])
    accepted_countries = [
        c.strip() for c in countries_raw.split(",") if c.strip()
    ]

    topics_raw = extract_section_text(soup, ["activity topics"])
    topics = [t.strip() for t in re.split(r"[\n,;]+", topics_raw) if t.strip()]

    deadline_raw = extract_section_text(soup, ["deadline for applications"])
    deadline_match = DEADLINE_RE.search(deadline_raw)
    deadline_iso = ""
    if deadline_match:
        dl_dt = parse_eu_date(deadline_match.group(1))
        if dl_dt:
            deadline_iso = dl_dt.strftime("%Y-%m-%d")

    description = extract_section_text(soup, ["description"])
    summary = make_basic_summary(description) if description else "See official page for details."

    return {
        "id": opp_id,
        "title": title,
        "host_country": host_country or "Unknown",
        "location": location or host_country or "Unknown",
        "activity_type": activity_type,
        "term": term,
        "start_date": start_iso,
        "end_date": end_iso,
        "duration_days": duration_days,
        "deadline": deadline_iso,
        "accepted_countries": accepted_countries,
        "topics": topics[:6],
        "summary": summary,
        "url": url,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape ESC volunteering opportunities.")
    parser.add_argument("--max-pages", type=int, default=5, help="Max listing pages to fetch")
    parser.add_argument("--delay", type=float, default=1.0, help="Polite delay between requests (sec)")
    parser.add_argument("--output", type=Path, default=Path("projects.json"), help="Output JSON path")
    args = parser.parse_args()

    cached: dict[str, dict[str, Any]] = {}
    if args.output.exists():
        try:
            old_data = json.loads(args.output.read_text(encoding="utf-8"))
            for item in old_data.get("projects", []):
                if "id" in item:
                    cached[str(item["id"])] = item
        except (json.JSONDecodeError, OSError):
            pass

    session = requests.Session()
    urls = discover_opportunity_urls(session, max_pages=args.max_pages, delay=args.delay)

    projects: list[dict[str, Any]] = []
    for idx, url in enumerate(urls, start=1):
        id_match = OPPORTUNITY_HREF_RE.search(url)
        opp_id = id_match.group(1) if id_match else url

        if opp_id in cached:
            projects.append(cached[opp_id])
            continue

        print(f"[{idx}/{len(urls)}] Fetching {url}")
        record = parse_opportunity_page(session, url)
        if record:
            projects.append(record)
        time.sleep(args.delay)

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": LISTING_URL,
        "count": len(projects),
        "projects": projects,
    }
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {len(projects)} projects to {args.output}")


if __name__ == "__main__":
    main()
