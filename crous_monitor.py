"""
CROUS housing monitor
=====================

Watches a search page of trouverunlogement.lescrous.fr and sends an email when
a residence appears or disappears, plus a summary every 12 hours. Runs without
a screen, for example as a systemd service on a small Linux server.

Settings are read from a `.env` file next to this script (see `.env.example`).
A sample systemd unit is at the bottom of this file.
"""

from __future__ import annotations

import json
import logging
import os
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html.parser import HTMLParser
from pathlib import Path

from dotenv import load_dotenv

# --------------------------------------------------------------------------
# Reading the search page
# --------------------------------------------------------------------------

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/149.0.0.0 Safari/537.36"
)


class CrousPageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.residence_ids: set[str] = set()
        self.visible_text_parts: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "svg"}:
            self._ignored_depth += 1
            return
        if self._ignored_depth > 0:
            return
        if tag == "a":
            href = dict(attrs).get("href", "")
            match = re.search(r"/tools/47/accommodations/(\d+)", href)
            if match:
                self.residence_ids.add(match.group(1))

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"}:
            if self._ignored_depth > 0:
                self._ignored_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._ignored_depth == 0:
            cleaned = re.sub(r"\s+", " ", data).strip()
            if cleaned:
                self.visible_text_parts.append(cleaned)


def fetch_residence_ids() -> set[str]:
    request = urllib.request.Request(
        SEARCH_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Connection": "close",
        },
    )

    with urllib.request.urlopen(request, timeout=15) as response:
        if response.status != 200:
            raise RuntimeError(f"Unexpected HTTP status: {response.status}")
        charset = response.headers.get_content_charset() or "utf-8"
        page_html = response.read().decode(charset, errors="replace")

    parser = CrousPageParser()
    parser.feed(page_html)
    visible_text = " ".join(parser.visible_text_parts)

    result_count_match = re.search(r"(\d+)\s+logements?\s+trouv", visible_text, flags=re.IGNORECASE)
    no_result_match = re.search(r"aucun\s+logement", visible_text, flags=re.IGNORECASE)

    if result_count_match is None and no_result_match is None:
        raise ValueError("The CROUS results section was not found.")

    expected_count = int(result_count_match.group(1)) if result_count_match is not None else 0
    if expected_count > 0 and not parser.residence_ids:
        raise ValueError("The page reports available housing, but no residence IDs could be extracted.")

    return parser.residence_ids


# --------------------------------------------------------------------------
# Config / logging
# --------------------------------------------------------------------------

load_dotenv()

SENDER_EMAIL = os.environ["SENDER_EMAIL"]
SENDER_PASSWORD = os.environ["SENDER_PASSWORD"]
RECEIVER_EMAIL = os.environ["RECEIVER_EMAIL"]
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "10"))
RECAP_INTERVAL_HOURS = 12

SEARCH_URL = os.environ["SEARCH_URL"]
LOCATION_NAME = os.getenv("LOCATION_NAME", "your area")

STATE_FILE = Path(__file__).with_name("crous_monitor_state.json")
RESIDENCE_URL_TEMPLATE = "https://trouverunlogement.lescrous.fr/tools/47/accommodations/{id}"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(Path(__file__).with_name("crous_monitor.log")),
    ],
)
log = logging.getLogger("crous_monitor")


# --------------------------------------------------------------------------
# Persistent state (survives restarts on the GCP instance)
# --------------------------------------------------------------------------

@dataclass
class MonitorState:
    known_ids: set[str] = field(default_factory=set)
    recap_added: int = 0
    recap_removed: int = 0
    last_recap_time: float = field(default_factory=time.time)

    @classmethod
    def load(cls) -> "MonitorState":
        if STATE_FILE.exists():
            try:
                data = json.loads(STATE_FILE.read_text())
                return cls(
                    known_ids=set(data.get("known_ids", [])),
                    recap_added=data.get("recap_added", 0),
                    recap_removed=data.get("recap_removed", 0),
                    last_recap_time=data.get("last_recap_time", time.time()),
                )
            except (json.JSONDecodeError, OSError) as exc:
                log.warning("Could not read state file (%s), starting fresh.", exc)
        return cls()

    def save(self) -> None:
        STATE_FILE.write_text(
            json.dumps(
                {
                    "known_ids": sorted(self.known_ids),
                    "recap_added": self.recap_added,
                    "recap_removed": self.recap_removed,
                    "last_recap_time": self.last_recap_time,
                }
            )
        )


# --------------------------------------------------------------------------
# Email sending
# --------------------------------------------------------------------------

def send_email(subject: str, html_body: str) -> None:
    message = MIMEMultipart("alternative")
    message["Subject"] = subject
    message["From"] = f"CROUS monitor <{SENDER_EMAIL}>"
    message["To"] = RECEIVER_EMAIL
    message.attach(MIMEText(html_body, "html"))

    context = ssl.create_default_context()
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
            server.starttls(context=context)
            server.login(SENDER_EMAIL, SENDER_PASSWORD)
            server.sendmail(SENDER_EMAIL, RECEIVER_EMAIL, message.as_string())
        log.info("Email sent: %s", subject)
    except smtplib.SMTPException as exc:
        log.error("Failed to send email (%s): %s", subject, exc)


def _wrap_html(inner: str) -> str:
    return f"""\
<html>
  <body style="font-family: 'Segoe UI', Arial, sans-serif; background:#f6f5fb; padding:24px;">
    <div style="max-width:560px;margin:auto;background:#ffffff;border-radius:16px;
                padding:28px;box-shadow:0 4px 14px rgba(0,0,0,0.08);">
      {inner}
      <p style="margin-top:28px;color:#8a8a8a;font-size:13px;">
        Sent automatically by the CROUS housing monitor.
      </p>
    </div>
  </body>
</html>
"""


def notify_new_residences(new_ids: set[str]) -> None:
    links = "".join(
        f'<li style="margin-bottom:6px;">'
        f'<a href="{RESIDENCE_URL_TEMPLATE.format(id=rid)}" '
        f'style="color:#5b4fd6;text-decoration:none;font-weight:600;">'
        f"Residence #{rid}</a></li>"
        for rid in sorted(new_ids)
    )
    inner = f"""
    <h2 style="color:#5b4fd6;margin-top:0;">🏠 New listings near {LOCATION_NAME}</h2>
    <p style="font-size:15px;color:#333;">
      {len(new_ids)} new residence{"s" if len(new_ids) != 1 else ""} in the CROUS search near {LOCATION_NAME}.
    </p>
    <ul style="font-size:15px;padding-left:20px;">{links}</ul>
    """
    send_email(
        subject=f"🏠 {len(new_ids)} new listing(s) near {LOCATION_NAME}",
        html_body=_wrap_html(inner),
    )


def notify_removed_residences(removed_ids: set[str]) -> None:
    items = "".join(f"<li>Residence #{rid}</li>" for rid in sorted(removed_ids))
    inner = f"""
    <h2 style="color:#e6704b;margin-top:0;">Listings no longer available</h2>
    <p style="font-size:15px;color:#333;">
      {len(removed_ids)} residence{"s" if len(removed_ids) != 1 else ""}
      no longer in the search.
    </p>
    <ul style="font-size:15px;padding-left:20px;">{items}</ul>
    """
    send_email(
        subject=f"{len(removed_ids)} listing(s) gone near {LOCATION_NAME}",
        html_body=_wrap_html(inner),
    )


def send_recap_email(state: MonitorState) -> None:
    now_str = datetime.now().strftime("%A %d %B, %H:%M")
    inner = f"""
    <h2 style="color:#5b4fd6;margin-top:0;">📊 Your 12-hour CROUS recap</h2>
    <p style="font-size:15px;color:#333;">Changes near {LOCATION_NAME} since the last summary ({now_str}):</p>
    <table style="width:100%;font-size:15px;border-collapse:collapse;margin-top:12px;">
      <tr>
        <td style="padding:8px 0;color:#333;">🟢 New listings</td>
        <td style="padding:8px 0;text-align:right;font-weight:700;color:#2e9e4f;">{state.recap_added}</td>
      </tr>
      <tr>
        <td style="padding:8px 0;color:#333;">🔴 Listings gone</td>
        <td style="padding:8px 0;text-align:right;font-weight:700;color:#e6704b;">{state.recap_removed}</td>
      </tr>
      <tr>
        <td style="padding:8px 0;color:#333;">📍 Currently available</td>
        <td style="padding:8px 0;text-align:right;font-weight:700;color:#5b4fd6;">{len(state.known_ids)}</td>
      </tr>
    </table>
    """
    send_email(subject=f"📊 12-hour CROUS summary, {LOCATION_NAME}", html_body=_wrap_html(inner))


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

def run_forever() -> None:
    state = MonitorState.load()
    log.info("Monitor starting. Currently tracking %d known residence(s).", len(state.known_ids))

    first_run = not state.known_ids and STATE_FILE.exists() is False

    while True:
        try:
            current_ids = fetch_residence_ids()

            if first_run:
                # Establish baseline silently on the very first run so we don't
                # blast an email claiming every existing listing is "new".
                state.known_ids = current_ids
                state.save()
                log.info("Baseline established with %d residence(s).", len(current_ids))
                first_run = False
            else:
                new_ids = current_ids - state.known_ids
                removed_ids = state.known_ids - current_ids

                if new_ids:
                    notify_new_residences(new_ids)
                    state.recap_added += len(new_ids)
                if removed_ids:
                    notify_removed_residences(removed_ids)
                    state.recap_removed += len(removed_ids)

                state.known_ids = current_ids
                state.save()

        except (urllib.error.URLError, RuntimeError, ValueError, TimeoutError) as exc:
            log.warning("Check failed (will retry next cycle): %s", exc)

        # 12-hour recap check
        if time.time() - state.last_recap_time >= RECAP_INTERVAL_HOURS * 3600:
            send_recap_email(state)
            state.recap_added = 0
            state.recap_removed = 0
            state.last_recap_time = time.time()
            state.save()

        time.sleep(CHECK_INTERVAL_MINUTES * 60)


if __name__ == "__main__":
    run_forever()


# --------------------------------------------------------------------------
# Sample systemd unit (save as /etc/systemd/system/crous-monitor.service,
# then `sudo systemctl daemon-reload && sudo systemctl enable --now crous-monitor`)
# --------------------------------------------------------------------------
#
# [Unit]
# Description=CROUS housing monitor
# After=network-online.target
# Wants=network-online.target
#
# [Service]
# Type=simple
# User=monitor
# WorkingDirectory=/opt/crous-monitor
# ExecStart=/usr/bin/python3 /opt/crous-monitor/crous_monitor.py
# Restart=always
# RestartSec=30
#
# [Install]
# WantedBy=multi-user.target
