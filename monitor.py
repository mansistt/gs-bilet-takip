#!/usr/bin/env python3
"""
Galatasaray Öncelikli Bilet Satış Takipçisi

Resmi galatasaray.org ana sayfası ve haber kategorilerindeki bilet duyurularını
tarar; yeni bir öncelikli bilet satışı (GSPlus, GSPara, GS Bonus, öncelikli satış)
tespit ettiğinde e-posta (Gmail SMTP vb.) gönderir.
Ayrıca duyurudaki öncelikli satış tarih/saatini okuyarak:
  1) İlk e-postaya tek tıkla takvime eklenebilen .ics daveti ekler.
  2) Satış başlamasına ~15-30 dakika kala otomatik ikinci hatırlatma e-postası gönderir.

Harici Python kütüphanesi gerektirmez (yalnızca Python standart kütüphanesi).
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE_URL = "https://www.galatasaray.org"
DEFAULT_SOURCE_URLS = [
    "https://www.galatasaray.org/",
    "https://www.galatasaray.org/haberler/futbol/43",
]

STATE_FILE = Path(__file__).resolve().parent / "state.json"
TR_TZ = timezone(timedelta(hours=3))

# Öncelikli bilet satışını işaret eden anahtar kelimeler (küçük harf, Türkçe uyumlu)
PRIORITY_KEYWORDS = [
    "öncelikli",
    "öncelik",
    "gsplus",
    "gs plus",
    "gspara",
    "gs para",
    "gs bonus",
    "gsbonus",
    "kombine sahipleri",
    "öncelikli satış",
    "öncelikli bilet",
]

# Sadece futbol istenirse kullanılabilecek hariç tutma kelimeleri (opsiyonel)
NON_FOOTBALL_KEYWORDS = [
    "basketbol",
    "voleybol",
    "sutopu",
    "tekerlekli sandalye",
    "kadın futbol",
]

TR_MONTHS = {
    "ocak": 1,
    "şubat": 2,
    "subat": 2,
    "mart": 3,
    "nisan": 4,
    "mayıs": 5,
    "mayis": 5,
    "haziran": 6,
    "temmuz": 7,
    "ağustos": 8,
    "agustos": 8,
    "eylül": 9,
    "eylul": 9,
    "ekim": 10,
    "kasım": 11,
    "kasim": 11,
    "aralık": 12,
    "aralik": 12,
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)


def tr_lower(text: str) -> str:
    """Türkçe büyük/küçük harf dönüşümü (İ -> i, I -> ı)."""
    return text.replace("İ", "i").replace("I", "ı").lower()


def clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(text or "")).strip()


class LinkCollector(HTMLParser):
    """galatasaray.org sayfalarından /haber/ bağlantılarını toplar."""

    def __init__(self) -> None:
        super().__init__()
        self.links: List[Tuple[str, str]] = []
        self._current_href: Optional[str] = None
        self._current_title_attr: str = ""
        self._current_text_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() == "a":
            attr_dict = dict(attrs)
            href = attr_dict.get("href")
            if href:
                self._current_href = href
                self._current_title_attr = attr_dict.get("title") or ""
                self._current_text_parts = []
        elif tag.lower() == "img" and self._current_href is not None:
            attr_dict = dict(attrs)
            alt = attr_dict.get("alt") or ""
            if alt and not self._current_title_attr:
                self._current_title_attr = alt

    def handle_data(self, data: str) -> None:
        if self._current_href is not None:
            self._current_text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._current_href is not None:
            text = clean_whitespace(" ".join(self._current_text_parts))
            title = text if len(text) >= len(self._current_title_attr) else clean_whitespace(self._current_title_attr)
            self.links.append((self._current_href, title))
            self._current_href = None
            self._current_title_attr = ""
            self._current_text_parts = []


class ArticleTextExtractor(HTMLParser):
    """Haber detay sayfasından okunabilir metni, başlığı ve Passo linkini çıkarır."""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self._in_h1 = False
        self.page_title_parts: List[str] = []
        self.h1_parts: List[str] = []
        self.text_parts: List[str] = []
        self.passo_url: Optional[str] = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif t == "h1":
            self._in_h1 = True
        elif t == "a" and not self.passo_url:
            href = dict(attrs).get("href") or ""
            if "passo.com.tr" in href.lower():
                self.passo_url = href.strip()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif t == "h1":
            self._in_h1 = False
        elif t in {"p", "br", "li", "div", "h1", "h2", "h3"} and self._skip_depth == 0:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.page_title_parts.append(data)
        if self._in_h1:
            self.h1_parts.append(data)
        if self._skip_depth == 0:
            self.text_parts.append(data)

    def get_title(self) -> str:
        h1 = clean_whitespace(" ".join(self.h1_parts))
        if h1:
            return h1
        return clean_whitespace(" ".join(self.page_title_parts))

    def get_text(self) -> str:
        raw = html.unescape("".join(self.text_parts))
        lines = [clean_whitespace(line) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def fetch_url(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.read().decode(charset, errors="replace")
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(exc):
            unverified_ctx = ssl._create_unverified_context()
            with urllib.request.urlopen(req, timeout=timeout, context=unverified_ctx) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace")
        raise


def normalize_article_url(href: str) -> Optional[str]:
    full = urllib.parse.urljoin(BASE_URL, href.strip())
    parsed = urllib.parse.urlparse(full)
    if "galatasaray.org" not in parsed.netloc.lower():
        return None
    if not re.search(r"^/haber/.+/\d+/?$", parsed.path):
        return None
    clean = parsed._replace(scheme="https", query="", fragment="").geturl().rstrip("/")
    return clean


def is_ticket_candidate(url: str, title: str) -> bool:
    """Ana sayfadaki alakasız haberleri atlayıp yalnızca bilet ile ilgili haberleri seçer."""
    combined = tr_lower(f"{url} {title}")
    return "bilet" in combined or "kombine" in combined or "passo" in combined


def extract_announcements(listing_html: str) -> List[Dict[str, str]]:
    parser = LinkCollector()
    parser.feed(listing_html)

    seen_urls: Dict[str, str] = {}
    for href, title in parser.links:
        norm_url = normalize_article_url(href)
        if not norm_url:
            continue
        if norm_url not in seen_urls or len(title) > len(seen_urls[norm_url]):
            seen_urls[norm_url] = title

    results: List[Dict[str, str]] = []
    for url, title in seen_urls.items():
        if not title:
            parts = url.rstrip("/").split("/")
            slug = parts[-2] if len(parts) >= 2 else url
            title = slug.replace("-", " ").title()
        if is_ticket_candidate(url, title):
            results.append({"url": url, "title": title})
    return results


def find_matching_keywords(text: str, keywords: List[str]) -> List[str]:
    lowered = tr_lower(text)
    return [kw for kw in keywords if tr_lower(kw) in lowered]


def parse_priority_sale_datetime(body_text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """
    Duyuru metnindeki öncelikli bilet satış tarih ve saatini (Türkiye saati, UTC+3) çıkarır.
    Örnek: '15 Aralık 2026 Salı günü saat 14:00'da GSPlus Premium ve GSPara...'
    """
    if not body_text:
        return None

    ref_now = now or datetime.now(TR_TZ)
    months_pattern = "|".join(TR_MONTHS.keys())
    date_time_re = re.compile(
        rf"(\d{{1,2}})\s+({months_pattern})(?:\s+(\d{{4}}))?"
        rf"(?:\s+[a-zçğıöşü]+)?(?:\s+günü)?"
        rf"\s+saat\s+(\d{{1,2}})[:.](\d{{2}})",
        re.IGNORECASE,
    )

    priority_markers = ["gsplus", "gs plus", "gspara", "gs para", "gs bonus", "gsbonus", "öncelikli"]
    candidates: List[Tuple[int, datetime]] = []

    for sentence in re.split(r"(?<=[.!?])\s+|\n+", body_text):
        low_sent = tr_lower(sentence)
        if not any(m in low_sent for m in priority_markers):
            continue

        for match in date_time_re.finditer(low_sent):
            day = int(match.group(1))
            month = TR_MONTHS.get(match.group(2))
            year = int(match.group(3)) if match.group(3) else ref_now.year
            hour = int(match.group(4))
            minute = int(match.group(5))
            if not month or not (1 <= day <= 31) or not (0 <= hour <= 23) or not (0 <= minute <= 59):
                continue

            # Yıl belirtilmemişse ve ay çok geride kaldıysa (örn. Aralık'ta Ocak maçı), sonraki yılı al
            if not match.group(3) and month < ref_now.month - 6:
                year += 1

            try:
                dt = datetime(year, month, day, hour, minute, tzinfo=TR_TZ)
            except ValueError:
                continue

            # Öncelik anahtar kelimesine en yakın tarih/saati tercih et
            after_text = low_sent[match.end() : match.end() + 90]
            before_text = low_sent[max(0, match.start() - 90) : match.start()]
            score = 0
            if any(m in after_text for m in priority_markers):
                score += 2
            if any(m in before_text for m in priority_markers):
                score += 1
            candidates.append((score, dt))

    if not candidates:
        return None

    # En yüksek skorlu (öncelik ifadesine en yakın), eşitlikte en erken tarihi döndür
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return candidates[0][1]


def build_ics_attachment(title: str, sale_dt: datetime, url: str, passo_url: str) -> bytes:
    """Telefon/bilgisayar takvimine tek tıkla eklenebilen 15 dk alarmlı .ics daveti üretir."""
    dt_start_utc = sale_dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dt_end_utc = (sale_dt + timedelta(minutes=30)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dt_stamp_utc = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    uid = f"gs-bilet-{dt_start_utc}@galatasaray-takip"

    safe_summary = title.replace("\n", " ").replace(",", r"\,")
    safe_desc = f"Passo: {passo_url}\\nDuyuru: {url}".replace(",", r"\,")

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//GS Bilet Takip//TR",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{dt_stamp_utc}",
        f"DTSTART:{dt_start_utc}",
        f"DTEND:{dt_end_utc}",
        f"SUMMARY:GS Öncelikli Bilet Satışı - {safe_summary}",
        f"DESCRIPTION:{safe_desc}",
        f"URL:{passo_url}",
        "BEGIN:VALARM",
        "TRIGGER:-PT15M",
        "ACTION:DISPLAY",
        "DESCRIPTION:Galatasaray öncelikli bilet satışı 15 dakika içinde başlıyor!",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def extract_relevant_snippet(body_text: str, keywords: List[str], max_lines: int = 8) -> str:
    """Öncelik/bilet/saat/tarih bilgisini içeren satırları özet olarak çıkarır."""
    lines = [line.strip() for line in body_text.splitlines() if len(line.strip()) > 20]
    scored: List[str] = []
    extra_hints = ["bilet", "satış", "passo", "saat", "tarih", "tl", "fiyat", "öncelik"]
    all_hints = [tr_lower(k) for k in keywords] + extra_hints

    for line in lines:
        low = tr_lower(line)
        if any(h in low for h in all_hints):
            if line not in scored:
                scored.append(line)
        if len(scored) >= max_lines:
            break

    if not scored:
        scored = lines[:max_lines]
    return "\n".join(scored)


def load_state(path: Path) -> Dict:
    if not path.exists():
        return {"initialized": False, "seen": {}, "reminders": []}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and "seen" in data:
                data.setdefault("reminders", [])
                return data
    except (json.JSONDecodeError, OSError):
        pass
    return {"initialized": False, "seen": {}, "reminders": []}


def save_state(path: Path, state: Dict) -> None:
    seen = state.get("seen", {})
    if len(seen) > 300:
        sorted_items = sorted(
            seen.items(),
            key=lambda kv: kv[1].get("first_seen", ""),
            reverse=True,
        )[:300]
        state["seen"] = dict(sorted_items)

    # Eski/gönderilmiş hatırlatmaları temizle (en son 50 kaydı tut)
    reminders = state.get("reminders", [])
    if len(reminders) > 50:
        state["reminders"] = reminders[-50:]

    with path.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")


def send_email(
    subject: str,
    text_body: str,
    html_body: str,
    ics_attachment: Optional[Tuple[str, bytes]] = None,
) -> None:
    smtp_host = os.environ.get("SMTP_HOST", "").strip() or "smtp.gmail.com"
    smtp_port = int(os.environ.get("SMTP_PORT", "").strip() or "465")
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    notify_email = os.environ.get("NOTIFY_EMAIL", "").strip() or smtp_user

    if not smtp_user or not smtp_pass:
        raise RuntimeError(
            "SMTP_USER veya SMTP_PASS ortam değişkeni eksik. "
            "GitHub Secrets ayarlarını kontrol edin."
        )

    recipients = [addr.strip() for addr in notify_email.split(",") if addr.strip()]

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"GS Bilet Takip <{smtp_user}>"
    msg["To"] = ", ".join(recipients)
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    if ics_attachment:
        filename, data = ics_attachment
        msg.add_attachment(data, maintype="text", subtype="calendar", filename=filename)

    context = ssl.create_default_context()
    if smtp_port == 465:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=25) as server:
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=25) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)


def build_notification_email(items: List[Dict]) -> Tuple[str, str, str, Optional[Tuple[str, bytes]]]:
    now_str = datetime.now(TR_TZ).strftime("%d.%m.%Y %H:%M TR")
    if len(items) == 1:
        subject = f"🎟️ GS Öncelikli Bilet Duyurusu: {items[0]['title']}"
    else:
        subject = f"🎟️ {len(items)} Yeni Galatasaray Bilet Duyurusu"

    text_lines = [
        "Galatasaray resmi sitesinde yeni bilet duyurusu tespit edildi!",
        "",
    ]
    html_cards = []
    ics_attachment: Optional[Tuple[str, bytes]] = None

    for item in items:
        kw_str = ", ".join(item["matched_keywords"]) if item["matched_keywords"] else "Bilet duyurusu"
        passo_link = item.get("passo_url") or "https://www.passo.com.tr/tr"
        sale_dt: Optional[datetime] = item.get("sale_dt")
        sale_str = sale_dt.strftime("%d.%m.%Y %H:%M (TSİ)") if sale_dt else None

        if sale_dt and not ics_attachment:
            ics_bytes = build_ics_attachment(item["title"], sale_dt, item["url"], passo_link)
            ics_attachment = ("gs-oncelikli-bilet.ics", ics_bytes)

        text_lines.append(f"Başlık: {item['title']}")
        if sale_str:
            text_lines.append(f"Öncelikli Satış Başlangıcı: {sale_str} (Satışa ~15-30 dk kala tekrar hatırlatma gelecek!)")
        text_lines.extend(
            [
                f"Eşleşen Kelimeler: {kw_str}",
                f"Resmi Duyuru: {item['url']}",
                f"Passo: {passo_link}",
                f"Özet:\n{item['snippet']}",
                "-" * 50,
            ]
        )

        safe_title = html.escape(item["title"])
        safe_url = html.escape(item["url"])
        safe_passo = html.escape(passo_link)
        safe_kw = html.escape(kw_str)
        safe_snippet = html.escape(item["snippet"]).replace("\n", "<br>")
        sale_badge = (
            f'<p style="margin:0 0 10px 0;padding:8px 12px;background:#FFF7D6;border:1px solid #FDB912;border-radius:6px;font-size:14px;color:#5c3d00;">'
            f'<strong>⏰ Öncelikli Satış Başlangıcı:</strong> {html.escape(sale_str)}<br>'
            f'<span style="font-size:12px;">Satışa ~15-30 dk kala otomatik hatırlatma maili gönderilecektir. Ekteki takvim dosyasını (.ics) telefonunuza ekleyebilirsiniz.</span>'
            f"</p>"
            if sale_str
            else ""
        )

        html_cards.append(
            f"""
            <div style="border:1px solid #e2e2e2;border-left:5px solid #A90432;border-radius:8px;padding:16px;margin-bottom:16px;background:#fff;">
              <h2 style="margin:0 0 8px 0;font-size:18px;color:#A90432;">{safe_title}</h2>
              {sale_badge}
              <p style="margin:0 0 10px 0;font-size:13px;color:#555;">
                <strong>Eşleşen ifadeler:</strong> {safe_kw}
              </p>
              <p style="margin:0 0 14px 0;font-size:14px;line-height:1.5;color:#222;">
                {safe_snippet}
              </p>
              <a href="{safe_url}" style="display:inline-block;background:#A90432;color:#FDB912;text-decoration:none;font-weight:bold;padding:10px 16px;border-radius:6px;margin-right:8px;">
                Resmi Duyuruyu Aç
              </a>
              <a href="{safe_passo}" style="display:inline-block;background:#222;color:#fff;text-decoration:none;font-weight:bold;padding:10px 16px;border-radius:6px;">
                Passo'ya Git
              </a>
            </div>
            """
        )

    text_lines.append(f"Kontrol zamanı: {now_str}")

    html_body = f"""
    <html>
      <body style="font-family:Arial,Helvetica,sans-serif;background:#f7f7f7;padding:20px;">
        <div style="max-width:640px;margin:0 auto;">
          <div style="background:#A90432;color:#FDB912;padding:14px 18px;border-radius:8px 8px 0 0;">
            <strong style="font-size:16px;">Galatasaray Bilet Takip Bildirimi</strong>
          </div>
          <div style="padding:16px 0;">
            {''.join(html_cards)}
          </div>
          <p style="font-size:12px;color:#888;">Kontrol zamanı: {now_str}</p>
        </div>
      </body>
    </html>
    """
    return subject, "\n".join(text_lines), html_body, ics_attachment


def build_reminder_email(reminder: Dict, minutes_left: int) -> Tuple[str, str, str]:
    sale_dt = datetime.fromisoformat(reminder["sale_iso"]).astimezone(TR_TZ)
    sale_str = sale_dt.strftime("%d.%m.%Y %H:%M (TSİ)")
    passo_link = reminder.get("passo_url") or "https://www.passo.com.tr/tr"
    title = reminder["title"]
    url = reminder["url"]

    when_text = f"{minutes_left} dakika sonra" if minutes_left > 0 else "ŞİMDİ"
    subject = f"⏰ ÖNCELİKLİ BİLET BAŞLIYOR ({when_text}): {title}"

    text_body = (
        f"HATIRLATMA: Galatasaray öncelikli bilet satışı {when_text} başlıyor!\n\n"
        f"Maç / Duyuru: {title}\n"
        f"Satış Başlangıcı: {sale_str}\n"
        f"Passo: {passo_link}\n"
        f"Resmi Duyuru: {url}\n"
    )
    html_body = f"""
    <html>
      <body style="font-family:Arial,Helvetica,sans-serif;background:#f7f7f7;padding:20px;">
        <div style="max-width:600px;margin:0 auto;border:2px solid #A90432;border-radius:10px;background:#fff;overflow:hidden;">
          <div style="background:#A90432;color:#FDB912;padding:16px 20px;">
            <strong style="font-size:18px;">⏰ Öncelikli Bilet Satışı {html.escape(when_text)} Başlıyor!</strong>
          </div>
          <div style="padding:20px;">
            <h2 style="margin:0 0 10px 0;color:#222;font-size:18px;">{html.escape(title)}</h2>
            <p style="margin:0 0 18px 0;font-size:15px;color:#333;">
              <strong>Satış Başlangıcı:</strong> {html.escape(sale_str)}
            </p>
            <a href="{html.escape(passo_link)}" style="display:inline-block;background:#A90432;color:#FDB912;text-decoration:none;font-weight:bold;padding:12px 20px;border-radius:6px;margin-right:10px;font-size:15px;">
              Hemen Passo'ya Git
            </a>
            <a href="{html.escape(url)}" style="display:inline-block;background:#333;color:#fff;text-decoration:none;font-weight:bold;padding:12px 18px;border-radius:6px;font-size:14px;">
              Duyuruyu Aç
            </a>
          </div>
        </div>
      </body>
    </html>
    """
    return subject, text_body, html_body


def check_pending_reminders(state: Dict, dry_run: bool = False) -> None:
    """Satış saatine 30 dakika veya daha az kalan planlı hatırlatmaları gönderir."""
    reminders = state.get("reminders", [])
    if not reminders:
        return

    now_tr = datetime.now(TR_TZ)
    for rem in reminders:
        if rem.get("reminded"):
            continue
        try:
            sale_dt = datetime.fromisoformat(rem["sale_iso"]).astimezone(TR_TZ)
        except (ValueError, KeyError):
            rem["reminded"] = True
            continue

        minutes_left = int((sale_dt - now_tr).total_seconds() // 60)
        # 30 dk kala (veya cron gecikirse başlangıçtan en fazla 10 dk sonrasına kadar) hatırlat
        if -10 <= minutes_left <= 30:
            subject, text_body, html_body = build_reminder_email(rem, max(0, minutes_left))
            if dry_run:
                print(f"\n--- DRY RUN HATIRLATMA ÖNİZLEME ---\nKonu: {subject}\n{text_body}")
            else:
                send_email(subject, text_body, html_body)
                print(f"Hatırlatma e-postası gönderildi: {rem['title']}")
                rem["reminded"] = True
        elif minutes_left < -10:
            # Çoktan geçmiş bir satışsa işaretle
            rem["reminded"] = True


def send_test_email() -> None:
    subject = "✅ Galatasaray Bilet Takip — Test E-postası"
    text_body = (
        "Tebrikler! Galatasaray öncelikli bilet takip sisteminiz e-posta gönderebiliyor.\n"
        "Bundan sonra yeni bir öncelikli bilet duyurusu yayımlandığında ve satışa 15-30 dakika kala "
        "bu adrese anında bildirim gelecektir."
    )
    html_body = """
    <html>
      <body style="font-family:Arial,Helvetica,sans-serif;padding:20px;">
        <div style="max-width:560px;margin:0 auto;border:1px solid #e2e2e2;border-left:5px solid #A90432;border-radius:8px;padding:18px;">
          <h2 style="margin-top:0;color:#A90432;">✅ Sistem Hazır!</h2>
          <p>Galatasaray öncelikli bilet takip sisteminiz başarıyla e-posta gönderebiliyor.</p>
          <p>Yeni bir öncelikli bilet duyurusu tespit edildiğinde ve satışa ~15-30 dk kala bu adrese anında bildirim gelecektir.</p>
        </div>
      </body>
    </html>
    """
    send_email(subject, text_body, html_body)
    print("Test e-postası başarıyla gönderildi.")


def run_check(dry_run: bool = False, seed_only: bool = False, force_notify: bool = False) -> int:
    source_urls_env = os.environ.get("SOURCE_URLS", "").strip()
    source_urls = [u.strip() for u in source_urls_env.split(",") if u.strip()] or DEFAULT_SOURCE_URLS

    match_mode = os.environ.get("MATCH_MODE", "priority").strip().lower()
    football_only = os.environ.get("FOOTBALL_ONLY", "false").strip().lower() == "true"
    notify_on_first_run = force_notify or (
        os.environ.get("NOTIFY_ON_FIRST_RUN", "false").strip().lower() == "true"
    )

    state = load_state(STATE_FILE)
    seen: Dict = state.setdefault("seen", {})
    reminders: List[Dict] = state.setdefault("reminders", [])
    is_first_run = not state.get("initialized", False)

    # Önce yaklaşan planlı satış hatırlatmalarını kontrol et
    check_pending_reminders(state, dry_run=dry_run)

    all_announcements: Dict[str, str] = {}
    successful_fetches = 0
    for src_url in source_urls:
        print(f"Taranıyor: {src_url}")
        try:
            listing_html = fetch_url(src_url)
            successful_fetches += 1
        except urllib.error.URLError as exc:
            print(f"HATA: {src_url} okunamadı: {exc}", file=sys.stderr)
            continue

        found = extract_announcements(listing_html)
        print(f"  -> {len(found)} bilet duyurusu bağlantısı bulundu.")
        for item in found:
            if item["url"] not in all_announcements or len(item["title"]) > len(all_announcements[item["url"]]):
                all_announcements[item["url"]] = item["title"]

    if successful_fetches == 0:
        print("KRİTİK HATA: Hiçbir kaynak URL okunamadı!", file=sys.stderr)
        return 1

    if not all_announcements:
        print("Bilet duyurusu bağlantısı bulunamadı.")
        if not dry_run:
            save_state(STATE_FILE, state)
        return 0

    now_iso = datetime.now(timezone.utc).isoformat()
    now_tr = datetime.now(TR_TZ)
    new_urls = [url for url in all_announcements if url not in seen]
    print(f"Toplam bilet duyurusu: {len(all_announcements)} | Yeni duyuru: {len(new_urls)}")

    if (is_first_run and not notify_on_first_run) or seed_only:
        print("İlk çalıştırma: Mevcut duyurular kaydediliyor (eski duyurular için e-posta atılmayacak).")
        for url, title in all_announcements.items():
            seen[url] = {"title": title, "first_seen": now_iso, "notified": False}
        state["initialized"] = True
        if not dry_run:
            save_state(STATE_FILE, state)
        return 0

    matched_items: List[Dict] = []
    for url in new_urls:
        title = all_announcements[url]
        body_text = ""
        passo_url: Optional[str] = None
        try:
            detail_html = fetch_url(url)
            extractor = ArticleTextExtractor()
            extractor.feed(detail_html)
            extracted_title = extractor.get_title()
            if extracted_title and len(extracted_title) > len(title):
                title = extracted_title
            body_text = extractor.get_text()
            passo_url = extractor.passo_url
        except urllib.error.URLError as exc:
            print(f"UYARI: Detay sayfası okunamadı ({url}): {exc}", file=sys.stderr)

        combined_text = f"{title}\n{body_text}"

        if football_only and find_matching_keywords(combined_text, NON_FOOTBALL_KEYWORDS):
            print(f"  [Atlandı - Futbol dışı] {title}")
            seen[url] = {"title": title, "first_seen": now_iso, "notified": False}
            continue

        matched_kw = find_matching_keywords(combined_text, PRIORITY_KEYWORDS)
        should_notify = (match_mode == "all_tickets") or bool(matched_kw)

        if should_notify:
            sale_dt = parse_priority_sale_datetime(body_text, now=now_tr)
            print(
                f"  [EŞLEŞTİ] {title} | Anahtar kelimeler: {matched_kw}"
                + (f" | Öncelikli satış: {sale_dt.strftime('%d.%m.%Y %H:%M')}" if sale_dt else "")
            )
            snippet = extract_relevant_snippet(body_text or title, matched_kw)
            matched_items.append(
                {
                    "url": url,
                    "title": title,
                    "matched_keywords": matched_kw,
                    "snippet": snippet,
                    "passo_url": passo_url,
                    "sale_dt": sale_dt,
                }
            )
            seen[url] = {"title": title, "first_seen": now_iso, "notified": True}

            # Satış gelecekteyse (~30 dk'dan fazla varsa) satış öncesi hatırlatma planla
            if sale_dt and (sale_dt - now_tr).total_seconds() > 30 * 60:
                if not any(r.get("url") == url for r in reminders):
                    reminders.append(
                        {
                            "url": url,
                            "title": title,
                            "passo_url": passo_url or "https://www.passo.com.tr/tr",
                            "sale_iso": sale_dt.isoformat(),
                            "reminded": False,
                        }
                    )
        else:
            print(f"  [Öncelik kelimesi yok] {title}")
            seen[url] = {"title": title, "first_seen": now_iso, "notified": False}

    state["initialized"] = True

    if matched_items:
        subject, text_body, html_body, ics_attachment = build_notification_email(matched_items)
        if dry_run:
            print("\n--- DRY RUN E-POSTA ÖNİZLEME ---")
            print(f"Konu: {subject}\n")
            print(text_body)
            if ics_attachment:
                print(f"\n[Takvim Eki Oluşturuldu]: {ics_attachment[0]} ({len(ics_attachment[1])} bayt)")
        else:
            send_email(subject, text_body, html_body, ics_attachment=ics_attachment)
            print(f"{len(matched_items)} duyuru için bildirim e-postası gönderildi.")

    if not dry_run:
        save_state(STATE_FILE, state)

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Galatasaray öncelikli bilet duyuru takipçisi")
    parser.add_argument("--dry-run", action="store_true", help="E-posta göndermeden ve state.json yazmadan test et")
    parser.add_argument("--force-notify", action="store_true", help="İlk çalıştırma olsa bile eşleşenleri göster/gönder")
    parser.add_argument("--test-email", action="store_true", help="SMTP ayarlarını doğrulamak için test e-postası gönder")
    parser.add_argument("--seed", action="store_true", help="Mevcut duyuruları e-posta atmadan state.json'a kaydet")
    parser.add_argument("--loop", type=int, default=1, help="Tek çalıştırmada kaç kez kontrol yapılacağı (varsayılan: 1)")
    parser.add_argument("--interval", type=int, default=60, help="Kontroller arası bekleme süresi, saniye (varsayılan: 60)")
    args = parser.parse_args()

    if args.test_email:
        send_test_email()
        return 0

    loops = max(1, args.loop)
    interval = max(5, args.interval)

    exit_code = 0
    for i in range(loops):
        if loops > 1:
            print(f"\n=== Kontrol {i + 1}/{loops} ===")
        code = run_check(dry_run=args.dry_run, seed_only=args.seed, force_notify=args.force_notify)
        if code != 0:
            exit_code = code
        if i < loops - 1:
            time.sleep(interval)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
