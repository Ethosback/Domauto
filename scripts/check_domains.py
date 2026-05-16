#!/usr/bin/env python3
"""
FR Domain Watcher
Pipeline : AFNIC diff → DNS → WHOIS → Wayback → Export XLSX → Mail
"""

import os
import sys
import io
import json
import hashlib
import smtplib
import logging
import zipfile
import time
import requests
import dns.resolver
import whois as whois_lib
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment

# ─── Configuration ────────────────────────────────────────────────────────────

GMAIL_ADDRESS      = os.environ["GMAIL_ADDRESS"]
GMAIL_APP_PASSWORD = os.environ["GMAIL_APP_PASSWORD"]
RECIPIENT_EMAIL    = os.environ["RECIPIENT_EMAIL"]

COOLDOWN_HOURS     = 12
AFNIC_URL          = "https://www.afnic.fr/wp-media/ftp/domaineTLD_Afnic/fr-active-domains-00.zip"

DNS_WORKERS        = 50
WHOIS_WORKERS      = 5
WAYBACK_WORKERS    = 10

DATA_DIR              = os.path.join(os.path.dirname(__file__), "..", "data")
HASH_FILE             = os.path.join(DATA_DIR, "last_hash.txt")
TIMESTAMP_FILE        = os.path.join(DATA_DIR, "last_run.txt")
PREVIOUS_DOMAINS_FILE = os.path.join(DATA_DIR, "previous_domains.txt")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ─── Helpers fichiers ──────────────────────────────────────────────────────────

def read_file(path, default=""):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except FileNotFoundError:
        return default

def write_file(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(content)

# ─── Garde-fou : cooldown 12h ─────────────────────────────────────────────────

def is_in_cooldown():
    last_run_str = read_file(TIMESTAMP_FILE)
    if not last_run_str:
        return False
    try:
        last_run = datetime.fromisoformat(last_run_str)
        delta = datetime.now(timezone.utc) - last_run
        if delta < timedelta(hours=COOLDOWN_HOURS):
            log.info(f"Cooldown actif — dernier run complet il y a {delta}. Stop.")
            return True
    except ValueError:
        pass
    return False

# ─── Téléchargement et hash AFNIC ─────────────────────────────────────────────

def download_afnic_zip():
    log.info("Téléchargement du fichier AFNIC...")
    resp = requests.get(AFNIC_URL, timeout=120)
    resp.raise_for_status()
    return resp.content

def compute_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def extract_domains_from_zip(zip_bytes: bytes) -> set:
    domains = set()
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        for name in z.namelist():
            with z.open(name) as f:
                for line in f:
                    line = line.decode("utf-8", errors="ignore").strip().lower()
                    if line and not line.startswith("#") and line.endswith(".fr"):
                        domains.add(line)
    log.info(f"{len(domains)} domaines actifs dans le fichier AFNIC")
    return domains

# ─── Diff AFNIC ───────────────────────────────────────────────────────────────

def get_dropped_domains(current_domains: set) -> list:
    previous_raw = read_file(PREVIOUS_DOMAINS_FILE)
    if not previous_raw:
        log.info("Pas de fichier précédent — initialisation, pas de diff possible.")
        write_file(PREVIOUS_DOMAINS_FILE, "\n".join(sorted(current_domains)))
        return []
    previous_domains = set(previous_raw.splitlines())
    dropped = list(previous_domains - current_domains)
    log.info(f"{len(dropped)} domaines détectés comme drops du jour")
    write_file(PREVIOUS_DOMAINS_FILE, "\n".join(sorted(current_domains)))
    return dropped

# ─── Filtre 1 : DNS ───────────────────────────────────────────────────────────

def dns_responds(domain: str) -> bool:
    for record in ("A", "NS", "MX"):
        try:
            dns.resolver.resolve(domain, record, lifetime=3)
            return True
        except Exception:
            pass
    return False

def filter_no_dns(domains: list) -> list:
    log.info(f"Filtre DNS ({DNS_WORKERS} threads) sur {len(domains)} domaines...")
    no_dns = []
    with ThreadPoolExecutor(max_workers=DNS_WORKERS) as ex:
        futures = {ex.submit(dns_responds, d): d for d in domains}
        for future in as_completed(futures):
            domain = futures[future]
            if not future.result():
                no_dns.append(domain)
    log.info(f"Après filtre DNS : {len(no_dns)} domaines sans réponse DNS")
    return no_dns

# ─── Filtre 2 : WHOIS ─────────────────────────────────────────────────────────

def whois_is_free(domain: str) -> bool:
    """Retourne True si le domaine n'a plus de registrar = vraiment libre."""
    try:
        data = whois_lib.whois(domain)
        registrar = data.registrar
        if registrar is None or registrar == "":
            return True
        return False
    except Exception:
        return True

def filter_whois_free(domains: list) -> list:
    log.info(f"Filtre WHOIS ({WHOIS_WORKERS} threads) sur {len(domains)} domaines...")
    free = []
    with ThreadPoolExecutor(max_workers=WHOIS_WORKERS) as ex:
        futures = {ex.submit(whois_is_free, d): d for d in domains}
        for future in as_completed(futures):
            domain = futures[future]
            if future.result():
                free.append(domain)
    log.info(f"Après filtre WHOIS : {len(free)} domaines vraiment libres")
    return free

# ─── Filtre 3 : Wayback Machine ───────────────────────────────────────────────

def has_wayback_history(domain: str) -> bool:
    try:
        url = f"https://archive.org/wayback/available?url={domain}"
        resp = requests.get(url, timeout=10)
        data = resp.json()
        return bool(data.get("archived_snapshots", {}).get("closest"))
    except Exception:
        return False

def filter_wayback(domains: list) -> list:
    log.info(f"Filtre Wayback ({WAYBACK_WORKERS} threads) sur {len(domains)} domaines...")
    with_history = []
    with ThreadPoolExecutor(max_workers=WAYBACK_WORKERS) as ex:
        futures = {ex.submit(has_wayback_history, d): d for d in domains}
        for future in as_completed(futures):
            domain = futures[future]
            if future.result():
                with_history.append(domain)
    log.info(f"Après filtre Wayback : {len(with_history)} domaines avec historique")
    return with_history

# ─── Export XLSX ──────────────────────────────────────────────────────────────

def create_xlsx(domains: list) -> bytes:
    wb = Workbook()
    ws = wb.active
    today = datetime.now().strftime("%d/%m/%Y")
    ws.title = f"Drops {today}"

    headers = ["Domaine", "Date détection"]
    header_fill = PatternFill("solid", fgColor="1F4E79")
    header_font = Font(color="FFFFFF", bold=True)

    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")

    for row, domain in enumerate(sorted(domains), 2):
        ws.cell(row=row, column=1, value=domain)
        ws.cell(row=row, column=2, value=today)

    ws.column_dimensions["A"].width = 40
    ws.column_dimensions["B"].width = 20

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

# ─── Envoi mail avec pièce jointe XLSX ───────────────────────────────────────

def send_email(domains: list):
    if not domains:
        log.info("Aucun domaine à envoyer.")
        return

    today_str = datetime.now().strftime("%d-%m-%Y")
    filename  = f"domaines-{today_str}.xlsx"

    subject = f"🟢 {len(domains)} domaine(s) .fr libres du {today_str}"
    body    = f"""Bonjour,

{len(domains)} domaine(s) .fr libres aujourd'hui (sans DNS, sans registrar WHOIS, avec historique Wayback).

Voir le fichier joint : {filename}

— FR Domain Watcher
"""

    msg = MIMEMultipart()
    msg["From"]    = GMAIL_ADDRESS
    msg["To"]      = RECIPIENT_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))

    xlsx_bytes = create_xlsx(domains)
    part = MIMEBase("application", "octet-stream")
    part.set_payload(xlsx_bytes)
    encoders.encode_base64(part)
    part.add_header("Content-Disposition", f'attachment; filename="{filename}"')
    msg.attach(part)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_ADDRESS, RECIPIENT_EMAIL, msg.as_string())

    log.info(f"Mail envoyé avec {len(domains)} domaine(s) ({filename}).")

# ─── Pipeline principal ───────────────────────────────────────────────────────

def main():
    log.info("=== FR Domain Watcher démarré ===")

    if is_in_cooldown():
        sys.exit(0)

    zip_bytes = download_afnic_zip()
    new_hash  = compute_hash(zip_bytes)
    old_hash  = read_file(HASH_FILE)

    if new_hash == old_hash:
        log.info("Fichier AFNIC inchangé — rien à faire.")
        sys.exit(0)

    log.info("Fichier AFNIC mis à jour — lancement du pipeline.")

    current_domains = extract_domains_from_zip(zip_bytes)
    dropped         = get_dropped_domains(current_domains)

    if not dropped:
        log.info("Aucun drop détecté.")
        write_file(HASH_FILE, new_hash)
        sys.exit(0)

    no_dns = filter_no_dns(dropped)
    if not no_dns:
        log.info("Aucun domaine sans DNS.")
        write_file(HASH_FILE, new_hash)
        sys.exit(0)

    whois_free = filter_whois_free(no_dns)
    if not whois_free:
        log.info("Aucun domaine libre selon WHOIS.")
        write_file(HASH_FILE, new_hash)
        sys.exit(0)

    with_history = filter_wayback(whois_free)
    if not with_history:
        log.info("Aucun domaine avec historique Wayback.")
        write_file(HASH_FILE, new_hash)
        sys.exit(0)

    send_email(with_history)

    write_file(HASH_FILE, new_hash)
    write_file(TIMESTAMP_FILE, datetime.now(timezone.utc).isoformat())

    log.info(f"=== Pipeline terminé — {len(with_history)} domaines envoyés ===")

if __name__ == "__main__":
    main()