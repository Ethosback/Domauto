from __future__ import annotations

import base64
import csv
import json
import os
import smtplib
import sys
import time
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from pathlib import Path

import dns.resolver
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


TARGET_URL = os.getenv(
    "EXPIREDDOMAINS_TARGET_URL",
    "https://member.expireddomains.net/domains/expiredfr/?flast24=1",
)
PAGE_SIZE = int(os.getenv("EXPIREDDOMAINS_PAGE_SIZE", "25"))
PAGE_RETRIES = int(os.getenv("EXPIREDDOMAINS_PAGE_RETRIES", "3"))
MAX_CONSECUTIVE_EMPTY_PAGES = int(os.getenv("EXPIREDDOMAINS_MAX_CONSECUTIVE_EMPTY_PAGES", "2"))
STORAGE_STATE_B64 = os.getenv("EXPIREDDOMAINS_STORAGE_STATE_B64", "").strip()
STORAGE_STATE_FILE = os.getenv("EXPIREDDOMAINS_STORAGE_STATE_FILE", "storage_state.json")
GMAIL_ADDRESS = os.environ["GMAIL_ADDRESS"]
GMAIL_APP_PASSWORD = os.environ["GMAIL_APP_PASSWORD"]
RECIPIENT_EMAIL = os.environ["RECIPIENT_EMAIL"]
RDAP_URL_TEMPLATE = "https://rdap.nic.fr/domain/{domain}"
DNS_TIMEOUT = float(os.getenv("DNS_TIMEOUT", "3"))
RDAP_TIMEOUT = int(os.getenv("RDAP_TIMEOUT", "15"))
RDAP_RETRIES = int(os.getenv("RDAP_RETRIES", "3"))
PAGE_TIMEOUT_MS = int(os.getenv("PAGE_TIMEOUT_MS", "60000"))
RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}


@dataclass
class CandidateDomain:
    domain: str
    dp: str
    cf: str
    tf: str
    source_status: str


def log_info(message: str) -> None:
    print(f"[INFO] {message}", flush=True)


def log_warn(message: str) -> None:
    print(f"[WARN] {message}", flush=True)


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def reports_dir(base_dir: Path, day: str) -> Path:
    return base_dir / "reports" / "daily" / day


def history_file(base_dir: Path) -> Path:
    return base_dir / "reports" / "history" / "expiredfr_available_domains.csv"


def sent_state_file(base_dir: Path) -> Path:
    return base_dir / "data" / "sent_domains.json"


def load_sent_domains(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return set(payload.get("domains", []))
    except (json.JSONDecodeError, OSError):
        return set()


def save_sent_domains(path: Path, domains: set[str]) -> None:
    ensure_dir(path.parent)
    payload = {
        "updated_on": date.today().isoformat(),
        "domains": sorted(domains),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def write_storage_state(base_dir: Path) -> Path:
    if not STORAGE_STATE_B64:
        raise RuntimeError(
            "Missing EXPIREDDOMAINS_STORAGE_STATE_B64 secret. "
            "Generate a Playwright storage_state.json locally first."
        )

    storage_state_path = base_dir / STORAGE_STATE_FILE
    decoded = base64.b64decode(STORAGE_STATE_B64.encode("utf-8"))
    storage_state_path.write_bytes(decoded)
    return storage_state_path


def build_paginated_url(start: int) -> str:
    if start <= 0:
        return TARGET_URL
    return f"https://member.expireddomains.net/domains/expiredfr/?start={start}&flast24=1#listing"


def ensure_valid_member_page(current_url: str, html: str) -> None:
    if "/login/" in current_url or "Login" in html:
        raise RuntimeError(
            "ExpiredDomains session is invalid or expired. Regenerate storage_state.json."
        )


def extract_listing_table(html: str):
    soup = BeautifulSoup(html, "html.parser")
    return soup.select_one("table.base1")


def parse_candidates_from_table(table) -> list[CandidateDomain]:
    rows = table.select("tbody tr")
    candidates: list[CandidateDomain] = []

    for row in rows:
        domain_cell = row.select_one("td.field_domain")
        if domain_cell is None:
            continue

        domain_link = domain_cell.select_one("a.namelinks")
        if domain_link is None:
            continue

        domain = (domain_link.get("title") or domain_link.get_text(" ", strip=True)).strip().lower()
        if not domain.endswith(".fr"):
            continue

        dp_cell = row.select_one("td.field_domainpop")
        dp = dp_cell.get_text(" ", strip=True) if dp_cell else ""

        cf_cell = row.select_one(
            "td.field_majesticseo_cf, td.field_majestic_citationflow, td.field_citationflow"
        )
        cf = cf_cell.get_text(" ", strip=True) if cf_cell else ""

        tf_cell = row.select_one(
            "td.field_majesticseo_tf, td.field_majestic_trustflow, td.field_trustflow"
        )
        tf = tf_cell.get_text(" ", strip=True) if tf_cell else ""

        status_link = row.select_one("td.field_whois a")
        source_status = status_link.get_text(" ", strip=True).lower() if status_link else ""

        candidates.append(
            CandidateDomain(
                domain=domain,
                dp=dp,
                cf=cf,
                tf=tf,
                source_status=source_status,
            )
        )

    return candidates


def scrape_expireddomains(storage_state_path: Path) -> list[CandidateDomain]:
    log_info("Opening ExpiredDomains with persisted session")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(storage_state=str(storage_state_path))
        page = context.new_page()
        page.set_default_timeout(PAGE_TIMEOUT_MS)

        deduped: dict[str, CandidateDomain] = {}
        page_index = 0
        consecutive_pages_without_data = 0

        while True:
            start = page_index * PAGE_SIZE
            page_url = build_paginated_url(start)
            log_info(f"Scraping ExpiredDomains page {page_index + 1} ({page_url})")
            page_candidates: list[CandidateDomain] | None = None
            page_error: str | None = None

            for attempt in range(1, PAGE_RETRIES + 1):
                try:
                    page.goto(page_url, wait_until="domcontentloaded")
                    page.wait_for_load_state("networkidle")
                except PlaywrightTimeoutError as exc:
                    page_error = f"ExpiredDomains page load timeout: {exc}"
                    log_warn(
                        f"Page {page_index + 1} attempt {attempt}/{PAGE_RETRIES} failed: "
                        f"{page_error}"
                    )
                    if attempt < PAGE_RETRIES:
                        time.sleep(min(attempt, 3))
                    continue

                html = page.content()
                current_url = page.url
                ensure_valid_member_page(current_url, html)

                table = extract_listing_table(html)
                if table is None:
                    page_error = "listing table not found"
                    log_warn(
                        f"Page {page_index + 1} attempt {attempt}/{PAGE_RETRIES} failed: "
                        f"{page_error}"
                    )
                    if attempt < PAGE_RETRIES:
                        time.sleep(min(attempt, 3))
                    continue

                page_candidates = parse_candidates_from_table(table)
                page_error = None
                break

            if page_candidates is None:
                consecutive_pages_without_data += 1
                log_warn(
                    f"Skipping page {page_index + 1} after {PAGE_RETRIES} failed attempt(s). "
                    f"Consecutive pages without data: {consecutive_pages_without_data}"
                )
            elif not page_candidates:
                consecutive_pages_without_data += 1
                log_info(
                    f"No rows on page {page_index + 1}. "
                    f"Consecutive pages without data: {consecutive_pages_without_data}"
                )
            else:
                consecutive_pages_without_data = 0
                log_info(f"Found {len(page_candidates)} row(s) on page {page_index + 1}")
                for candidate in page_candidates:
                    deduped[candidate.domain] = candidate

            if consecutive_pages_without_data >= MAX_CONSECUTIVE_EMPTY_PAGES:
                log_info(
                    f"Stopping pagination after {consecutive_pages_without_data} consecutive "
                    "pages without data"
                )
                break

            page_index += 1

        browser.close()

    log_info(f"{len(deduped)} candidate domain(s) scraped from ExpiredDomains")
    return list(deduped.values())


def dns_responds(domain: str) -> bool:
    resolver = dns.resolver.Resolver()
    resolver.lifetime = DNS_TIMEOUT
    resolver.timeout = DNS_TIMEOUT

    for record_type in ("A", "AAAA", "NS", "MX", "CNAME"):
        try:
            resolver.resolve(domain, record_type)
            return True
        except Exception:
            continue
    return False


def rdap_is_available(session: requests.Session, domain: str) -> bool:
    last_error: Exception | None = None
    url = RDAP_URL_TEMPLATE.format(domain=domain)

    for attempt in range(1, RDAP_RETRIES + 1):
        try:
            response = session.get(url, timeout=RDAP_TIMEOUT)
            if response.status_code == 404:
                return True
            if response.status_code == 200:
                return False
            if response.status_code in RETRYABLE_STATUS_CODES and attempt < RDAP_RETRIES:
                time.sleep(min(attempt, 3))
                continue
            response.raise_for_status()
            return False
        except requests.RequestException as exc:
            last_error = exc
            if attempt == RDAP_RETRIES:
                break
            time.sleep(min(attempt, 3))

    raise RuntimeError(f"RDAP check failed for {domain}: {last_error}")


def filter_available_domains(candidates: list[CandidateDomain]) -> list[dict[str, str]]:
    log_info(f"Checking DNS on {len(candidates)} candidate domain(s)")
    session = requests.Session()
    available: list[dict[str, str]] = []

    for index, candidate in enumerate(candidates, start=1):
        if index % 25 == 0 or index == len(candidates):
            log_info(f"DNS/RDAP progress: {index}/{len(candidates)}")

        if dns_responds(candidate.domain):
            continue

        try:
            rdap_available = rdap_is_available(session, candidate.domain)
        except RuntimeError as exc:
            log_warn(str(exc))
            continue

        if not rdap_available:
            continue

        available.append(
            {
                "domain": candidate.domain,
                "dp": candidate.dp,
                "cf": candidate.cf,
                "tf": candidate.tf,
                "source_status": candidate.source_status,
                "detected_on": date.today().isoformat(),
            }
        )

    session.close()
    log_info(f"{len(available)} domain(s) confirmed available after RDAP")
    return available


def write_daily_csv(path: Path, rows: list[dict[str, str]]) -> None:
    ensure_dir(path.parent)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["domain", "dp", "cf", "tf", "source_status", "detected_on"],
        )
        writer.writeheader()
        writer.writerows(rows)


def append_history_csv(path: Path, rows: list[dict[str, str]]) -> None:
    ensure_dir(path.parent)
    file_exists = path.exists()
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["domain", "dp", "cf", "tf", "source_status", "detected_on"],
        )
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)


def send_email(attachment_path: Path, rows: list[dict[str, str]]) -> None:
    if not rows:
        log_info("No newly available domains to email.")
        return

    today_str = date.today().isoformat()
    subject = f"{len(rows)} domaine(s) .fr disponible(s) - {today_str}"
    body = "\n".join(
        [
            "Bonjour,",
            "",
            f"{len(rows)} domaine(s) .fr ont ete confirmes disponibles aujourd'hui.",
            "",
            "Voir le CSV joint.",
            "",
            "ExpiredDomains + AFNIC RDAP watcher",
        ]
    )

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = GMAIL_ADDRESS
    message["To"] = RECIPIENT_EMAIL
    message.set_content(body)
    message.add_attachment(
        attachment_path.read_bytes(),
        maintype="text",
        subtype="csv",
        filename=attachment_path.name,
    )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        server.send_message(message)

    log_info(f"Email sent to {RECIPIENT_EMAIL}")


def main() -> int:
    base_dir = repo_root()
    today = date.today().isoformat()
    storage_state_path = write_storage_state(base_dir)

    candidates = scrape_expireddomains(storage_state_path)
    available_domains = filter_available_domains(candidates)

    sent_path = sent_state_file(base_dir)
    already_sent = load_sent_domains(sent_path)
    new_rows = [row for row in available_domains if row["domain"] not in already_sent]

    if not new_rows:
        log_info("No new available .fr domains after deduplication.")
        return 0

    for row in new_rows:
        already_sent.add(row["domain"])
    save_sent_domains(sent_path, already_sent)

    daily_path = reports_dir(base_dir, today) / "expiredfr_available.csv"
    history_path = history_file(base_dir)
    write_daily_csv(daily_path, new_rows)
    append_history_csv(history_path, new_rows)
    send_email(daily_path, new_rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
