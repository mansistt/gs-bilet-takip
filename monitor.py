#!/usr/bin/env python3
"""
Galatasaray Öncelikli Bilet Satış Takipçisi

Resmi galatasaray.org bilet duyuruları sayfasını tarar, yeni bir öncelikli
bilet satışı duyurusu tespit ettiğinde e-posta (Gmail SMTP vb.) gönderir.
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
from datetime import datetime, timezone
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE_URL = "https://www.galatasaray.org"
DEFAULT_SOURCE_URLS = [
    "https://www.galatasaray.org/haberler/biletler/115",
]

STATE_FILE = Path(__file__).resolve().parent / "state.json"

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
    """galatasaray.org haber listesi sayfasından /haber/ bağlantılarını toplar."""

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
    """Haber detay sayfasından okunabilir metni ve başlığı çıkarır."""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self._in_h1 = False
        self.page_title_parts: List[str] = []
        self.h1_parts: List[str] = []
        self.text_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif t == "h1":
            self._in_h1 = True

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
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        data = resp.read()
        return data.decode(charset, errors="replace")


def normalize_article_url(href: str) -> Optional[str]:
    full = urllib.parse.urljoin(BASE_URL, href.strip())
    parsed = urllib.parse.urlparse(full)
    if "galatasaray.org" not in parsed.netloc.lower():
        return None
    # Haber detay bağlantıları genelde /haber/<kategori>/<slug>/<id> biçimindedir
    if not re.search(r"^/haber/.+/\d+/?$", parsed.path):
        return None
    clean = parsed._replace(query="", fragment="").geturl().rstrip("/")
    return clean


def extract_announcements(listing_html: str) -> List[Dict[str, str]]:
    parser = LinkCollector()
    parser.feed(listing_html)

    seen_urls: Dict[str, str] = {}
    for href, title in parser.links:
        norm_url = normalize_article_url(href)
        if not norm_url:
            continue
        # Aynı URL birden fazla kez (görsel + başlık) geçebilir; en uzun başlığı tut
        if norm_url not in seen_urls or len(title) > len(seen_urls[norm_url]):
            seen_urls[norm_url] = title

    results: List[Dict[str, str]] = []
    for url, title in seen_urls.items():
        if not title:
            # URL slug'ından okunabilir başlık üret
            parts = url.rstrip("/").split("/")
            slug = parts[-2] if len(parts) >= 2 else url
            title = slug.replace("-", " ").title()
        results.append({"url": url, "title": title})
    return results


def find_matching_keywords(text: str, keywords: List[str]) -> List[str]:
    lowered = tr_lower(text)
    found = []
    for kw in keywords:
        if tr_lower(kw) in lowered:
            found.append(kw)
    return found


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
        return {"initialized": False, "seen": {}}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and "seen" in data:
                return data
    except (json.JSONDecodeError, OSError):
        pass
    return {"initialized": False, "seen": {}}


def save_state(path: Path, state: Dict) -> None:
    # Dosya büyümesini önlemek için en son 300 kaydı tut
    seen = state.get("seen", {})
    if len(seen) > 300:
        sorted_items = sorted(
            seen.items(),
            key=lambda kv: kv[1].get("first_seen", ""),
            reverse=True,
        )[:300]
        state["seen"] = dict(sorted_items)

    with path.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")


def send_email(subject: str, text_body: str, html_body: str) -> None:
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


def build_notification_email(items: List[Dict]) -> Tuple[str, str, str]:
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if len(items) == 1:
        subject = f"🎟️ GS Öncelikli Bilet Duyurusu: {items[0]['title']}"
    else:
        subject = f"🎟️ {len(items)} Yeni Galatasaray Bilet Duyurusu"

    text_lines = [
        "Galatasaray resmi sitesinde yeni bilet duyurusu tespit edildi!",
        "",
    ]
    html_cards = []

    for item in items:
        kw_str = ", ".join(item["matched_keywords"]) if item["matched_keywords"] else "Bilet duyurusu"
        text_lines.extend(
            [
                f"Başlık: {item['title']}",
                f"Eşleşen Kelimeler: {kw_str}",
                f"Bağlantı: {item['url']}",
                f"Özet:\n{item['snippet']}",
                "-" * 50,
            ]
        )

        safe_title = html.escape(item["title"])
        safe_url = html.escape(item["url"])
        safe_kw = html.escape(kw_str)
        safe_snippet = html.escape(item["snippet"]).replace("\n", "<br>")

        html_cards.append(
            f"""
            <div style="border:1px solid #e2e2e2;border-left:5px solid #A90432;border-radius:8px;padding:16px;margin-bottom:16px;background:#fff;">
              <h2 style="margin:0 0 8px 0;font-size:18px;color:#A90432;">{safe_title}</h2>
              <p style="margin:0 0 10px 0;font-size:13px;color:#555;">
                <strong>Eşleşen ifadeler:</strong> {safe_kw}
              </p>
              <p style="margin:0 0 14px 0;font-size:14px;line-height:1.5;color:#222;">
                {safe_snippet}
              </p>
              <a href="{safe_url}" style="display:inline-block;background:#A90432;color:#FDB912;text-decoration:none;font-weight:bold;padding:10px 16px;border-radius:6px;margin-right:8px;">
                Resmi Duyuruyu Aç
              </a>
              <a href="https://www.passo.com.tr/tr" style="display:inline-block;background:#222;color:#fff;text-decoration:none;font-weight:bold;padding:10px 16px;border-radius:6px;">
                Passo'ya Git
              </a>
            </div>
            """
        )

    text_lines.append(f"Passo: https://www.passo.com.tr/tr")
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
    return subject, "\n".join(text_lines), html_body


def send_test_email() -> None:
    subject = "✅ Galatasaray Bilet Takip — Test E-postası"
    text_body = (
        "Tebrikler! Galatasaray öncelikli bilet takip sisteminiz e-posta gönderebiliyor.\n"
        "Bundan sonra yeni bir öncelikli bilet duyurusu yayımlandığında bu adrese anında bildirim gelecektir."
    )
    html_body = """
    <html>
      <body style="font-family:Arial,Helvetica,sans-serif;padding:20px;">
        <div style="max-width:560px;margin:0 auto;border:1px solid #e2e2e2;border-left:5px solid #A90432;border-radius:8px;padding:18px;">
          <h2 style="margin-top:0;color:#A90432;">✅ Sistem Hazır!</h2>
          <p>Galatasaray öncelikli bilet takip sisteminiz başarıyla e-posta gönderebiliyor.</p>
          <p>Yeni bir öncelikli bilet duyurusu tespit edildiğinde bu adrese anında bildirim gelecektir.</p>
        </div>
      </body>
    </html>
    """
    send_email(subject, text_body, html_body)
    print("Test e-postası başarıyla gönderildi.")


def run_check(dry_run: bool = False, seed_only: bool = False) -> int:
    source_urls_env = os.environ.get("SOURCE_URLS", "").strip()
    source_urls = [u.strip() for u in source_urls_env.split(",") if u.strip()] or DEFAULT_SOURCE_URLS

    match_mode = os.environ.get("MATCH_MODE", "priority").strip().lower()
    football_only = os.environ.get("FOOTBALL_ONLY", "false").strip().lower() == "true"
    notify_on_first_run = os.environ.get("NOTIFY_ON_FIRST_RUN", "false").strip().lower() == "true"

    state = load_state(STATE_FILE)
    seen: Dict = state.setdefault("seen", {})
    is_first_run = not state.get("initialized", False)

    all_announcements: Dict[str, str] = {}
    for src_url in source_urls:
        print(f"Taranıyor: {src_url}")
        try:
            listing_html = fetch_url(src_url)
        except urllib.error.URLError as exc:
            print(f"UYARI: {src_url} okunamadı: {exc}", file=sys.stderr)
            continue

        found = extract_announcements(listing_html)
        print(f"  -> {len(found)} duyuru bağlantısı bulundu.")
        for item in found:
            if item["url"] not in all_announcements or len(item["title"]) > len(all_announcements[item["url"]]):
                all_announcements[item["url"]] = item["title"]

    if not all_announcements:
        print("Hiç duyuru bağlantısı bulunamadı; site yapısı değişmiş veya geçici erişim sorunu olabilir.")
        return 0

    now_iso = datetime.now(timezone.utc).isoformat()
    new_urls = [url for url in all_announcements if url not in seen]
    print(f"Toplam duyuru: {len(all_announcements)} | Yeni duyuru: {len(new_urls)}")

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
        try:
            detail_html = fetch_url(url)
            extractor = ArticleTextExtractor()
            extractor.feed(detail_html)
            extracted_title = extractor.get_title()
            if extracted_title and len(extracted_title) > len(title):
                title = extracted_title
            body_text = extractor.get_text()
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
            print(f"  [EŞLEŞTİ] {title} | Anahtar kelimeler: {matched_kw}")
            snippet = extract_relevant_snippet(body_text or title, matched_kw)
            matched_items.append(
                {
                    "url": url,
                    "title": title,
                    "matched_keywords": matched_kw,
                    "snippet": snippet,
                }
            )
            seen[url] = {"title": title, "first_seen": now_iso, "notified": True}
        else:
            print(f"  [Öncelik kelimesi yok] {title}")
            seen[url] = {"title": title, "first_seen": now_iso, "notified": False}

    state["initialized"] = True

    if matched_items:
        subject, text_body, html_body = build_notification_email(matched_items)
        if dry_run:
            print("\n--- DRY RUN E-POSTA ÖNİZLEME ---")
            print(f"Konu: {subject}\n")
            print(text_body)
        else:
            send_email(subject, text_body, html_body)
            print(f"{len(matched_items)} duyuru için bildirim e-postası gönderildi.")

    if not dry_run:
        save_state(STATE_FILE, state)

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Galatasaray öncelikli bilet duyuru takipçisi")
    parser.add_argument("--dry-run", action="store_true", help="E-posta göndermeden ve state.json yazmadan test et")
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

    for i in range(loops):
        if loops > 1:
            print(f"\n=== Kontrol {i + 1}/{loops} ===")
        run_check(dry_run=args.dry_run, seed_only=args.seed)
        if i < loops - 1:
            time.sleep(interval)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
