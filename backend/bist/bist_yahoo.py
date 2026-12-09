"""Yahoo Finance istek koruma katmani (2026-12-09) - iki is yapar:

1) Gunluk mum ONBELLEGI: tarama (BIST fetch_row / ABD fetch_row_us) her
   hisse icin zaten 1 yillik gunluk mumu cekiyor - grafik endpoint'leri
   (/api/history, /api/indicators) ayni veriyi istiyor. Tarama cektigini
   buraya yazar, grafik once buraya bakar: havuzdaki hisselerde grafik
   acmak Yahoo'ya EK istek atmaz.

2) RATE-LIMIT DURAKLATMASI: herhangi bir Yahoo cagrisi 429 ("Too Many
   Requests") alinca PAUSE_SECONDS boyunca HICBIR yeni Yahoo istegi
   atilmaz (tarama, grafik, ust serit, benchmark) - kisitlama devam
   ederken vurmaya devam etmek onu uzatiyordu. Bu sure boyunca ekranlar
   onbellekteki/son taramadaki veriyle calisir.

Bagimlilik: projedeki HICBIR dosyayi import ETMEZ (yaprak modul) - hem
bist/ hem us/ modulleri bunu import eder. Durum process-ici bellekte
(gunicorn TEK worker, bkz. CLAUDE.md "Deploy sureci"); backfill script'leri
ayri process oldugu icin kendi kopyalarini tasir.
"""

import threading
import time

try:
    from yfinance.exceptions import YFRateLimitError
except ImportError:  # eski/yeni yfinance surumlerinde yeri degisirse metinden tanimaya devam eder
    YFRateLimitError = None


# --- Rate-limit duraklatmasi ---

PAUSE_SECONDS = 15 * 60

_pause_lock = threading.Lock()
_paused_until = 0.0


class YahooPaused(Exception):
    """Duraklatma surerken Yahoo'ya gidilmesi gereken (onbellekte karsiligi
    olmayan) bir istek geldiginde firlatilir."""


def is_rate_limit_error(exc) -> bool:
    if YFRateLimitError is not None and isinstance(exc, YFRateLimitError):
        return True
    text = str(exc).lower()
    return "too many requests" in text or "rate limit" in text


def note_error(exc) -> bool:
    """Yahoo cagrisinda yakalanan bir hatayi bildirir - rate-limit ise
    duraklatmayi baslatir/uzatir ve True doner. Diger hatalar (ag, bos
    veri, delisted hisse) duraklatma BASLATMAZ."""
    global _paused_until
    if not is_rate_limit_error(exc):
        return False
    with _pause_lock:
        was_paused = time.time() < _paused_until
        _paused_until = time.time() + PAUSE_SECONDS
    if not was_paused:
        # "[UYARI]" - Yonetici Paneli'nin hata loglari filtresine takilsin diye.
        print(f"[UYARI] Yahoo rate-limit (429) - Yahoo istekleri {PAUSE_SECONDS // 60} dakika duraklatildi.")
    return True


def paused() -> bool:
    return time.time() < _paused_until


def paused_remaining_seconds() -> int:
    return max(0, int(_paused_until - time.time()))


def ensure_allowed() -> None:
    if paused():
        raise YahooPaused(f"Yahoo istekleri duraklatildi ({paused_remaining_seconds()} sn kaldi)")


# --- Gunluk mum onbellegi ---

# Yahoo sembolu (AKBNK.IS / AAPL) -> (fetched_at, DataFrame, closed_at_fetch).
# closed_at_fetch: veri piyasa KAPALIYKEN mi cekildi (o zaman seans acilana
# kadar degismez, bkz. bist_web._raw_history_fresh). Yazma/okuma tek bir
# dict atamasi - GIL altinda atomik, ayri kilit gerekmez.
history_cache = {}


def store_history(symbol: str, hist, market_open: bool) -> None:
    """Tarama ya da grafik endpoint'inin cektigi 1 yillik gunluk mumu
    (period="1y", interval="1d", auto_adjust=False - IKISI de ayni
    parametrelerle ceker) onbellege yazar. Bos veri yazilmaz."""
    if hist is None or hist.empty:
        return
    history_cache[symbol] = (time.time(), hist, not market_open)


def get_history_entry(symbol: str):
    return history_cache.get(symbol)
