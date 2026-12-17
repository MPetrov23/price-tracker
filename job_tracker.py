"""
Job Tracker - известява в Telegram за нови обяви за работа
===========================================================
За всеки сайт взема страницата с резултати, намира линковете към обяви
(по regex), сравнява ги с вече видените (seen_jobs.json) и праща известие
за новите.

Режими:
  python job_tracker.py             нормално пускане
  python job_tracker.py --diagnose  проверка какво вижда скриптът на всеки сайт
                                    (HTTP статус, блокиране, намерени обяви);
                                    записва debug_*.html за преглед

Първо пускане на сайт: всички текущи обяви се записват като "видени" без
известия (иначе ще получиш десетки съобщения наведнъж).

Telegram: TELEGRAM_TOKEN и TELEGRAM_CHAT_ID от environment variables.
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

# ------------------------------------------------------------------
# САЙТОВЕ
# ------------------------------------------------------------------
# link_regex: напасва се върху пълния URL на линк (без query/fragment).
# Regex-ите по-долу са предположения за формата на URL-ите на обявите -
# провери ги с --diagnose и ги поправи при нужда.
SITES = [
    {
        "name": "jobs.bg",
        "url": (
            "https://www.jobs.bg/front_job_search.php?subm=1&categories%5B%5D=56"
            "&domains%5B%5D=20&domains%5B%5D=21&is_distance_job=1"
        ),
        "link_regex": r"^https?://(www\.)?jobs\.bg/job/\d+",
        "enabled": False,  # връща 403 (bot-защита) към сървърите на GitHub
    },
    {
        "name": "dev.bg - Customer Support",
        "url": "https://dev.bg/company/jobs/customer-support/?_job_location=remote",
        "link_regex": r"^https?://dev\.bg/company/jobads/[^/]+/?$",
    },
    {
        "name": "dev.bg - Technical Support",
        "url": "https://dev.bg/company/jobs/technical-support/?_job_location=remote",
        "link_regex": r"^https?://dev\.bg/company/jobads/[^/]+/?$",
    },
]

STATE_FILE = Path(__file__).parent / "seen_jobs.json"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "bg-BG,bg;q=0.9,en;q=0.8",
}

MAX_INDIVIDUAL_ALERTS = 10  # при повече нови обяви наведнъж - обобщение
FAIL_ALERT_AFTER = 3  # известие за проблем след толкова поредни неуспеха
PRUNE_AFTER_DAYS = 120  # колко дълго помним видените обяви
BLOCK_MARKERS = ("just a moment", "cf-chl", "attention required", "access denied")


# ------------------------------------------------------------------
# TELEGRAM
# ------------------------------------------------------------------
def send_notification(message: str):
    print(f"🔔 {message}")
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            data={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "disable_web_page_preview": "true",
            },
            timeout=10,
        )
        if not resp.ok:
            print(f"⚠️  Telegram грешка: {resp.status_code} {resp.text}")
    except requests.RequestException as exc:
        print(f"⚠️  Telegram заявката се провали: {exc}")


# ------------------------------------------------------------------
# ИЗВЛИЧАНЕ НА ОБЯВИ
# ------------------------------------------------------------------
def clean_url(href: str, base_url: str) -> str:
    """Пълен URL без query и fragment (за стабилен ключ)."""
    full = urljoin(base_url, href)
    parts = urlsplit(full)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def extract_jobs(html: str, base_url: str, link_regex: str) -> dict:
    """Връща {url: заглавие} за всички линкове, напаснали link_regex."""
    soup = BeautifulSoup(html, "html.parser")
    pattern = re.compile(link_regex)
    jobs = {}
    for a in soup.find_all("a", href=True):
        url = clean_url(a["href"], base_url)
        if not pattern.search(url):
            continue
        title = a.get_text(" ", strip=True) or a.get("title") or a.get("aria-label") or ""
        title = re.sub(r"\s+", " ", title).strip()
        # един линк често е няколко пъти (лого, заглавие, бутон) - пазим най-дългия текст
        if url not in jobs or len(title) > len(jobs[url]):
            jobs[url] = title
    return jobs


def fetch_page(site: dict):
    """Връща (html, None) или (None, причина)."""
    try:
        resp = requests.get(site["url"], headers=HEADERS, timeout=20)
    except requests.RequestException as exc:
        return None, f"грешка при заявка: {exc}"

    if resp.status_code in (403, 429, 503):
        return None, f"HTTP {resp.status_code} - вероятно блокирано от bot-защита"
    if not resp.ok:
        return None, f"HTTP {resp.status_code}"

    head = resp.text.lower()[:5000]
    if any(marker in head for marker in BLOCK_MARKERS):
        return None, "страница с проверка срещу ботове (нужен реален браузър)"
    return resp.text, None


def fetch_jobs(site: dict):
    html, err = fetch_page(site)
    if err:
        return None, err
    jobs = extract_jobs(html, site["url"], site["link_regex"])
    if not jobs:
        return None, "не са намерени обяви (сайтът зарежда съдържанието с JavaScript или структурата е сменена)"
    return jobs, None


# ------------------------------------------------------------------
# СЪСТОЯНИЕ
# ------------------------------------------------------------------
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print("⚠️  seen_jobs.json е повреден - започвам начисто")
    return {"sites": {}}


def save_state(state: dict):
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8"
    )


def prune(seen: dict):
    cutoff = (datetime.now() - timedelta(days=PRUNE_AFTER_DAYS)).isoformat(timespec="seconds")
    for url in [u for u, meta in seen.items() if meta.get("first_seen", "") < cutoff]:
        del seen[url]


# ------------------------------------------------------------------
# ОСНОВНА ЛОГИКА
# ------------------------------------------------------------------
def run_once():
    state = load_state()
    now = datetime.now().isoformat(timespec="seconds")
    print(f"\n=== Проверка за обяви: {now} ===\n")

    for site in SITES:
        name = site["name"]
        s = state["sites"].setdefault(
            name, {"seen": {}, "fail_streak": 0, "initialized": False}
        )

        jobs, err = fetch_jobs(site)

        if err:
            s["fail_streak"] += 1
            print(f"⚠️  {name}: {err} (поредни неуспеха: {s['fail_streak']})")
            if s["fail_streak"] == FAIL_ALERT_AFTER:
                send_notification(f"⚠️ {name}: {s['fail_streak']} поредни неуспешни проверки.\n{err}")
            time.sleep(2)
            continue

        if s["fail_streak"] >= FAIL_ALERT_AFTER:
            send_notification(f"✅ {name}: проверките отново работят.")
        s["fail_streak"] = 0

        new_urls = [u for u in jobs if u not in s["seen"]]
        print(f"✅ {name}: {len(jobs)} обяви, {len(new_urls)} нови")

        if not s["initialized"]:
            s["initialized"] = True
            send_notification(f"✅ Следенето на {name} е стартирано ({len(jobs)} текущи обяви записани).")
        else:
            for url in new_urls[:MAX_INDIVIDUAL_ALERTS]:
                title = jobs[url] or "(без заглавие)"
                send_notification(f"🆕 Нова обява - {name}\n{title}\n{url}")
            extra = len(new_urls) - MAX_INDIVIDUAL_ALERTS
            if extra > 0:
                send_notification(f"…и още {extra} нови обяви в {name}.")

        for url in new_urls:
            s["seen"][url] = {"title": jobs[url], "first_seen": now}
        prune(s["seen"])
        time.sleep(2)  # учтива пауза между сайтовете

    save_state(state)


def diagnose():
    """Показва какво вижда скриптът на всеки сайт - за настройка на link_regex."""
    for i, site in enumerate(SITES, 1):
        print(f"\n--- {site['name']} ---\n{site['url']}")
        try:
            resp = requests.get(site["url"], headers=HEADERS, timeout=20)
        except requests.RequestException as exc:
            print(f"грешка при заявка: {exc}")
            continue
        html = resp.text
        Path(__file__).parent.joinpath(f"debug_{i}.html").write_text(html, encoding="utf-8")
        head = html.lower()[:5000]
        blocked = any(m in head for m in BLOCK_MARKERS)
        print(f"HTTP {resp.status_code}, {len(html)} символа, bot-проверка: {'ДА' if blocked else 'не'}")

        soup = BeautifulSoup(html, "html.parser")
        all_links = [clean_url(a["href"], site["url"]) for a in soup.find_all("a", href=True)]
        jobs = extract_jobs(html, site["url"], site["link_regex"])
        print(f"всички линкове: {len(all_links)}, напаснали link_regex: {len(jobs)}")
        for url, title in list(jobs.items())[:5]:
            print(f"  • {title[:70]!r} -> {url}")
        if not jobs and all_links:
            print("  примерни линкове (за да се нагоди link_regex):")
            for link in list(dict.fromkeys(all_links))[:15]:
                print(f"    {link}")


if __name__ == "__main__":
    if "--diagnose" in sys.argv:
        diagnose()
    else:
        run_once()