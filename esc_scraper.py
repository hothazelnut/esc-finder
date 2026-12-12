#!/usr/bin/env python3
"""
Playwright-powered scraper for European Solidarity Corps (ESC) volunteering
opportunities on the European Youth Portal (https://youth.europa.eu).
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
from playwright.sync_api import Page, sync_playwright

BASE_URL = "https://youth.europa.eu"
LISTING_URL = f"{BASE_URL}/go-abroad/volunteering/opportunities_en"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

DATE_RANGE_RE = re.compile(
    r"From\s+(\d{2}/\d{2}/\d{4})\s+to\s+(\d{2}/\d{2}/\d{4})", re.IGNORECASE
)
DEADLINE_RE = re.compile(r"(\d{2}/\d{2}/\d{4})")
OPPORTUNITY_HREF_RE = re.compile(r"/solidarity/(?:opportunity|placement)/(\d+)_en")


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
    for tag in soup.find_all(["h2", "h3", "h4", "h5", "dt", "strong", "label", "div", "span"]):
        if tag.name in ("div", "span") and len(tag.get_text(" ", strip=True)) > 60:
            continue
        label = tag.get_text(" ", strip=True).lower()
        if any(kw == label or kw in label for kw in heading_keywords):
            nxt = tag.find_next_sibling()
            if nxt:
                text = nxt.get_text(" ", strip=True)
                if text and text.lower() != label:
                    return text
            parent = tag.parent
            if parent:
                for child in parent.find_all(["p", "div", "dd", "ul"], recursive=False):
                    if child is tag:
                        continue
                    text = child.get_text(", ", strip=True)
                    if text and text.lower() != label:
                        return text
    return ""


def discover_urls_with_playwright(page: Page, max_clicks: int = 130) -> list[str]:
    seen_ids: set[str] = set()
    urls: list[str] = []

    def collect_from_html(html: str) -> int:
        added = 0
        for match in OPPORTUNITY_HREF_RE.finditer(html):
            opp_id = match.group(1)
            if opp_id not in seen_ids:
                seen_ids.add(opp_id)
                urls.append(urljoin(BASE_URL, match.group(0)))
                added += 1
        return added

    print(f"Opening {LISTING_URL} in headless browser...")
    page.goto(LISTING_URL, wait_until="networkidle", timeout=60000)

    # Dismiss cookie banner if shown
    for btn_text in ["Accept only essential cookies", "Accept all cookies"]:
        try:
            btn = page.get_by_role("button", name=btn_text)
            if btn.is_visible(timeout=2000):
                btn.click()
                time.sleep(0.5)
                break
        except Exception:
            pass

    # Wait for first batch of opportunity links
    try:
        page.wait_for_selector(
            'a[href*="/solidarity/opportunity/"], a[href*="/solidarity/placement/"]',
            timeout=25000,
        )
    except Exception:
        print("Warning: timed out waiting for opportunity links on initial load.")

    collect_from_html(page.content())
    print(f"[initial] discovered {len(urls)} opportunities")

    stale_clicks = 0
    for click_num in range(1, max_clicks + 1):
        load_more = page.get_by_role("button", name=re.compile(r"load more", re.I))
        try:
            if not load_more.is_visible(timeout=3000):
                print("No more 'Load more' button visible — reached end of list.")
                break
            load_more.scroll_into_view_if_needed()
            load_more.click()
            time.sleep(1.5)
        except Exception:
            print("Finished clicking 'Load more'.")
            break

        added = collect_from_html(page.content())
        if click_num % 10 == 0 or added == 0:
            print(f"[click {click_num}] +{added} new (total: {len(urls)})")

        if added == 0:
            stale_clicks += 1
            if stale_clicks >= 3:
                print("No new opportunities after 3 clicks — stopping discovery.")
                break
        else:
            stale_clicks = 0

    return urls


def parse_html_to_record(html: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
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

    deadline_raw = extract_section_text(soup, ["deadline for applications"]) or full_text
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


def fetch_opportunity_detail(
    session: requests.Session, page: Page, url: str
) -> dict[str, Any] | None:
    # Try fast static HTTP first
    try:
        resp = session.get(url, headers=HEADERS, timeout=20)
        if resp.status_code == 200 and "activity dates" in resp.text.lower():
            return parse_html_to_record(resp.text, url)
    except requests.RequestException:
        pass

    # Fallback to Playwright if detail page is JS-rendered
    try:
        page.goto(url, wait_until="networkidle", timeout=30000)
        return parse_html_to_record(page.content(), url)
    except Exception as exc:
        print(f"  ! Failed to load {url}: {exc}")
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape ESC volunteering opportunities.")
    parser.add_argument("--max-clicks", type=int, default=130, help="Max 'Load more' clicks")
    parser.add_argument("--max-new", type=int, default=250, help="Max new detail pages to fetch per run")
    parser.add_argument("--delay", type=float, default=0.5, help="Polite delay between requests (sec)")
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
    projects: list[dict[str, Any]] = []
    fetched_new = 0

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(user_agent=HEADERS["User-Agent"])
        page = context.new_page()

        urls = discover_urls_with_playwright(page, max_clicks=args.max_clicks)
        print(f"Total unique opportunity URLs discovered: {len(urls)}")

        for idx, url in enumerate(urls, start=1):
            id_match = OPPORTUNITY_HREF_RE.search(url)
            opp_id = id_match.group(1) if id_match else url

            if opp_id in cached:
                projects.append(cached[opp_id])
                continue

            if fetched_new >= args.max_new:
                continue

            fetched_new += 1
            if fetched_new % 25 == 1:
                print(f"[new {fetched_new}/{args.max_new}] Fetching {url} (item {idx}/{len(urls)})")

            record = fetch_opportunity_detail(session, page, url)
            if record:
                projects.append(record)
                cached[opp_id] = record
            time.sleep(args.delay)

        browser.close()

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": LISTING_URL,
        "count": len(projects),
        "projects": projects,
    }
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {len(projects)} projects to {args.output} ({fetched_new} newly fetched)")


if __name__ == "__main__":
    main()
