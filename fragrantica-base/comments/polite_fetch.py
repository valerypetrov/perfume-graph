"""Polite, resumable request pacer for Fragrantica scraping (anti-ban by design).

Encodes the standing scraping constraint, independent of which Cloudflare
bypass the scraper ends up using:

  * base inter-request delay  U(4, 9) s  plus uniform jitter
  * with p = 0.02 a long human-like pause of U(30, 90) s
  * AIMD on HTTP 429 / 503 / Cloudflare challenge:
        on block  -> delay *= 2.0   (multiplicative back-off, cap 300 s)
        on success -> delay -= 1 s  (additive recovery, floor 4 s)

Method-agnostic: hand it any ``fetch(url) -> (status_code, text)`` callable
(curl_cffi, cloudscraper, a headless browser navigation, ...). Progress (the set
of already-fetched keys and the current delay) is checkpointed to a JSON state
file after every request, so an interrupted run resumes where it left off and
re-running never re-fetches what is already collected.

Dedupe-by-key and the actual review parsing live in the scraper; this module
only paces requests and records progress.
"""
from __future__ import annotations

import json
import os
import random
import time


def _blocked(status: int, text: str) -> bool:
    """True if the response looks like a rate-limit / Cloudflare block."""
    if status in (403, 429, 503):
        head = (text or "")[:4000].lower()
        # 403 alone is ambiguous; only treat it as a block with a CF signature.
        if status != 403:
            return True
        return ("challenge-platform" in head or "cf-chl" in head
                or "just a moment" in head or "attention required" in head
                or "cloudflare" in head)
    head = (text or "")[:4000].lower()
    if ("challenge-platform" in head or "cf-chl" in head
            or "just a moment" in head):
        return True
    # ajax.php rate-limits with HTTP 200 + JSON body {"error":"Too many requests"}
    body = (text or "")[:500].lstrip()
    if body.startswith("{") and "too many requests" in body.lower():
        return True
    return False


class PoliteFetcher:
    def __init__(
        self,
        fetch,
        state_path: str | None = None,
        base_lo: float = 4.0,
        base_hi: float = 9.0,
        long_pause_p: float = 0.02,
        long_pause_lo: float = 30.0,
        long_pause_hi: float = 90.0,
        min_delay: float = 4.0,
        max_delay: float = 300.0,
        backoff: float = 2.0,
        add: float = 1.0,
        max_retries: int = 4,
    ):
        self.fetch = fetch
        self.state_path = state_path
        self.base_lo, self.base_hi = base_lo, base_hi
        self.long_pause_p = long_pause_p
        self.long_pause_lo, self.long_pause_hi = long_pause_lo, long_pause_hi
        self.min_delay, self.max_delay = min_delay, max_delay
        self.backoff, self.add = backoff, add
        self.max_retries = max_retries
        self.delay = base_lo
        self.done: set[str] = set()
        self._load()

    # ---- checkpointing -------------------------------------------------
    def _load(self) -> None:
        if self.state_path and os.path.exists(self.state_path):
            try:
                with open(self.state_path, encoding="utf-8") as fh:
                    st = json.load(fh)
                self.done = set(st.get("done", []))
                self.delay = float(st.get("delay", self.delay))
            except (json.JSONDecodeError, OSError, ValueError):
                pass

    def _save(self) -> None:
        if not self.state_path:
            return
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"delay": self.delay, "done": sorted(self.done)}, fh)
        os.replace(tmp, self.state_path)

    # ---- pacing --------------------------------------------------------
    def _sleep(self) -> None:
        jitter = random.uniform(0, max(0.0, self.base_hi - self.base_lo))
        delay = self.delay + jitter
        if random.random() < self.long_pause_p:
            delay += random.uniform(self.long_pause_lo, self.long_pause_hi)
        time.sleep(delay)

    # ---- public --------------------------------------------------------
    def get(self, url: str, key: str | None = None):
        """Politely fetch ``url``.

        Returns ``(status, text)``, or ``None`` when ``key`` was already fetched
        in a previous (resumed) run. Backs off with AIMD and retries up to
        ``max_retries`` times while the response looks blocked.
        """
        if key is not None and key in self.done:
            return None
        status, text = None, ""
        for _ in range(self.max_retries):
            self._sleep()
            status, text = self.fetch(url)
            if not _blocked(status, text):
                self.delay = max(self.min_delay, self.delay - self.add)
                if key is not None:
                    self.done.add(key)
                self._save()
                return status, text
            self.delay = min(self.max_delay, self.delay * self.backoff)
            self._save()
        return status, text  # retries exhausted; caller inspects the last one