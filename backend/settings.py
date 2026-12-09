"""Ayarlar ekrani (2026-11-06'da eklendi, bkz. CLAUDE.md) icin iş katmani -
kullanicinin elle sectigi otomatik al/sat kriterleri VE Telegram SKOR
sinyali bildirim kriterini okur/yazar. Dogrudan calistirilmaz.

Bu dosya BILINCLI olarak bist_scanner.py'den AYRI - kullanici "otomatik
alim satim kriterleriyle telegram mesaj kriterlerini birbirinden ayiralim,
bu akisi isleyen backend dosyasi settings.py olmali" dedi. bist_scanner.py'nin
get_db_connection()/_DB_LOCK'unu kullanmak icin BU dosyayi import eder - ters
yonde bir import (bist_scanner.py'nin bunu import etmesi) DAIRESEL
olurdu, bu yuzden bist_scanner.py bu dosyayi HIC import ETMEZ (kriter
okuyan 2 yer - bist_paper_trading.py: run_paper_trading_cycle()/bist_scanner.py:
_send_push_notifications() - paper_account sutunlarini DOGRUDAN SQL ile
okur, buradaki fonksiyonlari CAGIRMAZ).

bist_web.py bu modulu import edip /api/settings/criteria route'unu
buradaki fonksiyonlara delege eder (bist_web.py "WEB sunum katmani",
bu dosya "is katmani" - bist_scanner.py/bist_web.py ayrimiyla
AYNI mimari ilke, SADECE Ayarlar ekranina ozel/daha kucuk olceginde)."""

import os
import sys

# bist_scanner.py artik backend/bist/ icinde (2026-11-14'te tasindi, bkz.
# CLAUDE.md "Dosyalar bist/ klasorune tasindi") - bu dosya backend/'de
# KALDIGI icin onu bulabilmek icin backend/bist/ sys.path'e eklenir.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "bist"))

import bist_scanner as scanner  # noqa: E402

# Kullanicinin secebilecegi TEK gecerli etiket kumeleri - AL tarafinda SAT
# etiketlerinin secilmesi anlamsiz oldugu icin (otomatik alim SADECE bu yone
# ozgu bir strateji) kasitli olarak sinirlandirildi. "STOP"/"TARGET" GERCEK
# skor etiketleri DEGIL - fiyat-bazli stop-loss/hedef kontrolunu
# (paper_trading.run_paper_trading_cycle()) ac/kapa yapan birer SAHTE ("pseudo")
# etiket. "NOTR" SAT tarafina 2026-11-10'da eklendi (kullanici istegi:
# "ayarlarda otomatik sat kriterine notr kriterini de ekleyelim") - secilirse
# skoru NOTR'e DONEN (GUCLU_AL/AL'dan dusen) bir pozisyon da otomatik
# satilir. VARSAYILAN olarak (_DEFAULT_SELL_ZONE, bist_scanner.py)
# SECILI DEGIL - bu DAVRANIS DEGISIKLIGI mevcut hesaplari ETKILEMEZ, kullanici
# Ayarlar'dan ELLE isaretlerse devreye girer.
PAPER_BUY_CRITERIA_OPTIONS = ("AL", "GUCLU_AL", "MUTLAK_AL")
PAPER_SELL_CRITERIA_OPTIONS = ("SAT", "GUCLU_SAT", "MUTLAK_SAT", "NOTR", "STOP", "TARGET")
# Genel SKOR sinyali Telegram bildirimini (scanner._send_push_notifications,
# 🟢/🔴 ile gelen "X hissesi GUCLU AL'a gecti" mesajlari) tetikleyen etiketler -
# otomatik alim/satim kriterinden (PAPER_BUY_CRITERIA_OPTIONS/PAPER_SELL_CRITERIA_OPTIONS)
# TAMAMEN BAGIMSIZ, kendi DB sutunu (notify_criteria) var.
PAPER_NOTIFY_CRITERIA_OPTIONS = ("GUCLU_AL", "MUTLAK_AL", "GUCLU_SAT", "MUTLAK_SAT")
# Endeks kapsami (2026-11-18'de eklendi, kullanici istegi: "otomatik sinyal
# gonderiminde ve otomatik satin alma tarafinda hangi hisselerde mesaj
# gonderecegini secebilmeli... bist 30 bist 100 ve hepsi olarak secimlerinden
# sadece biri yapilmali") - TEK bir ortak ayar, HEM Telegram SKOR sinyali
# bildirimini (scanner._send_push_notifications) HEM otomatik alim adayligini
# (paper_trading.run_paper_trading_cycle()'daki candidate dongusu) AYNI anda
# etkiler - buy/sell/notify kriterlerinden (HANGI SKOR etiketleri) TAMAMEN
# BAGIMSIZ bir BOYUT, onlarla CARPIMSAL calisir (orn. "GUCLU_AL" secili VE
# kapsam "BIST30" ise, SADECE BIST30 icindeki GUCLU_AL gecisleri bildirilir/
# alinir). SADECE otomatik YENI alimi ve bildirimi etkiler - zaten ACIK bir
# pozisyonun SATISI (sinyal tersi/stop/hedef/sure asimi) kapsamdan BAGIMSIZ,
# her zaman normal kurallarina gore calisir (bir hisse ceyreklik rebalans'ta
# endeks disina cikabilir, elde tutulan bir pozisyonu bu yuzden satamamak
# mantiksiz olurdu - "Sorunlu" isaretinin SADECE alimi durdurup satisi
# etkilememesiyle AYNI ilke).
PAPER_INDEX_SCOPE_OPTIONS = ("BIST30", "BIST100", "ALL")
# ABD (USD sanal hesabi) endeks kapsami (2026-12-08) - SADECE USD hesabinin
# otomatik YENI alimini filtreler (ABD icin Telegram skor bildirimi yok).
# Dow 30 Nasdaq-100'un alt kumesi DEGIL, uc ayri secenek.
US_INDEX_SCOPE_OPTIONS = ("DOW30", "NDX100", "SP500", "ALL")


def get_paper_criteria() -> dict:
    """Kullanicinin elle sectigi UC AYRI kriter kumesini + endeks kapsamini
    DB'den okur: "buy"/"sell" (otomatik alim/satimi tetikler,
    paper_trading.run_paper_trading_cycle() kullanir), "notify" (SADECE
    Telegram SKOR sinyali bildirimini tetikler, scanner._send_push_notifications()
    kullanir - buy/sell'den BILINCLI olarak AYRI) ve "index_scope"
    (BIST30/BIST100/ALL - hem notify hem otomatik YENI alimi filtreler,
    bkz. yukaridaki PAPER_INDEX_SCOPE_OPTIONS). Bos liste (kullanici bir
    grubun TUMUNU bilerek secmemis) o yonde (alim/satim/bildirim) hic
    islem yapilmadigi anlamina gelir, bu KASITLI (kullanicinin kendi
    secimi)."""
    conn = scanner.get_db_connection()
    try:
        row = conn.execute(
            "SELECT buy_criteria, sell_criteria, notify_criteria, index_scope, hourly_report_enabled, "
            "auto_enabled FROM paper_account WHERE id = 1"
        ).fetchone()
        if row is None:
            return {
                "buy": list(scanner._STRONG_BUY_ZONE),
                "sell": list(scanner._DEFAULT_SELL_ZONE),
                "notify": list(scanner._DEFAULT_NOTIFY_ZONE),
                "index_scope": scanner._DEFAULT_INDEX_SCOPE,
                "hourly_report": True,
                "bist_auto_enabled": True,
                **_get_us_settings(conn),
            }
        return {
            "buy": [s for s in row["buy_criteria"].split(",") if s],
            "sell": [s for s in row["sell_criteria"].split(",") if s],
            "notify": [s for s in row["notify_criteria"].split(",") if s],
            "index_scope": row["index_scope"],
            "hourly_report": bool(row["hourly_report_enabled"]),
            "bist_auto_enabled": bool(row["auto_enabled"]),
            **_get_us_settings(conn),
        }
    finally:
        conn.close()


def _get_us_settings(conn) -> dict:
    row = conn.execute("SELECT auto_enabled, index_scope FROM paper_account_usd WHERE id = 1").fetchone()
    if row is None:
        return {"us_auto_enabled": False, "us_index_scope": "ALL"}
    return {"us_auto_enabled": bool(row["auto_enabled"]), "us_index_scope": row["index_scope"]}


def set_bist_auto_enabled(enabled: bool) -> None:
    """BIST hesabinda otomatik alimi ac/kapa (2026-12-09). Varsayilan ACIK.
    Kapaliyken acik BIST pozisyonlarinin cikis kurallari yine calisir."""
    with scanner._DB_LOCK:
        conn = scanner.get_db_connection()
        try:
            conn.execute("UPDATE paper_account SET auto_enabled = ? WHERE id = 1", (1 if enabled else 0,))
            conn.commit()
        finally:
            conn.close()


def set_us_auto_enabled(enabled: bool) -> None:
    """USD hesabinda otomatik alimi ac/kapa (2026-12-08). Varsayilan KAPALI -
    ABD backtest'inde sinyal girisleri rastgele girislerden iyi cikmadi (bkz.
    CLAUDE.md). Kapaliyken acik USD pozisyonlarinin cikis kurallari yine calisir."""
    with scanner._DB_LOCK:
        conn = scanner.get_db_connection()
        try:
            conn.execute("UPDATE paper_account_usd SET auto_enabled = ? WHERE id = 1", (1 if enabled else 0,))
            conn.commit()
        finally:
            conn.close()


def set_us_index_scope(scope) -> bool:
    if scope not in US_INDEX_SCOPE_OPTIONS:
        return False
    with scanner._DB_LOCK:
        conn = scanner.get_db_connection()
        try:
            conn.execute("UPDATE paper_account_usd SET index_scope = ? WHERE id = 1", (scope,))
            conn.commit()
        finally:
            conn.close()
    return True


def _clean_criteria_labels(labels, allowed) -> str:
    """Verilen etiket listesini `allowed` kumesine gore filtreler (gecersiz
    bir etiket sessizce ATILIR, hata FIRLATILMAZ - cagiran taraf/API zaten
    kendi dogrulamasini yapmali), tekrarlari sirayi koruyarak eler ve
    DB'ye yazilacak virgullu string'e cevirir."""
    seen = set()
    result = []
    for label in labels:
        if label in allowed and label not in seen:
            seen.add(label)
            result.append(label)
    return ",".join(result)


def set_paper_buy_criteria(labels) -> None:
    """Otomatik ALIM'i tetikleyen skor etiket kumesini degistirir -
    PAPER_BUY_CRITERIA_OPTIONS disindaki degerler sessizce elenir. Mevcut
    ACIK pozisyonlara dokunmaz, sadece paper_trading.run_paper_trading_cycle()'in
    bundan sonraki dongulerde hangi YENI gecisleri alim adayi sayacagini
    degistirir."""
    value = _clean_criteria_labels(labels, PAPER_BUY_CRITERIA_OPTIONS)
    with scanner._DB_LOCK:
        conn = scanner.get_db_connection()
        try:
            conn.execute("UPDATE paper_account SET buy_criteria = ? WHERE id = 1", (value,))
            conn.commit()
        finally:
            conn.close()


def set_paper_sell_criteria(labels) -> None:
    """Otomatik SATIM'i tetikleyen kriter kumesini degistirir -
    PAPER_SELL_CRITERIA_OPTIONS disindaki degerler sessizce elenir. Skor
    etiketleri (SAT/GUCLU_SAT/MUTLAK_SAT) hem auto HEM manual acik
    pozisyonlari ETKILER. "STOP"/"TARGET" (GERCEK skor DEGIL) ise SADECE
    auto pozisyonlarin fiyat-bazli stop/hedef kontrolunu ac/kapa yapar
    (manual'de zaten hep NULL). Sure asimi kurali bundan BAGIMSIZ, hep
    aktif (SADECE auto)."""
    value = _clean_criteria_labels(labels, PAPER_SELL_CRITERIA_OPTIONS)
    with scanner._DB_LOCK:
        conn = scanner.get_db_connection()
        try:
            conn.execute("UPDATE paper_account SET sell_criteria = ? WHERE id = 1", (value,))
            conn.commit()
        finally:
            conn.close()


def set_paper_notify_criteria(labels) -> None:
    """Telegram SKOR sinyali bildirimini (scanner._send_push_notifications)
    tetikleyen etiket kumesini degistirir - PAPER_NOTIFY_CRITERIA_OPTIONS
    disindaki degerler sessizce elenir. buy_criteria/sell_criteria'dan
    TAMAMEN BAGIMSIZ - bu ayari degistirmek otomatik alim/satim davranisini
    HIC ETKILEMEZ, SADECE Telegram'a gidip gitmeyecegini belirler."""
    value = _clean_criteria_labels(labels, PAPER_NOTIFY_CRITERIA_OPTIONS)
    with scanner._DB_LOCK:
        conn = scanner.get_db_connection()
        try:
            conn.execute("UPDATE paper_account SET notify_criteria = ? WHERE id = 1", (value,))
            conn.commit()
        finally:
            conn.close()


def is_hourly_report_enabled() -> bool:
    """Saatlik Telegram K/Z raporu acik mi (2026-12-08) - bist_web.py:
    _maybe_send_hourly_paper_report() her saat basinda okur. Satir/sutun
    okunamazsa eski davranis (acik) varsayilir."""
    conn = scanner.get_db_connection()
    try:
        row = conn.execute("SELECT hourly_report_enabled FROM paper_account WHERE id = 1").fetchone()
        return True if row is None else bool(row["hourly_report_enabled"])
    finally:
        conn.close()


def set_hourly_report_enabled(enabled: bool) -> None:
    """Saatlik Telegram K/Z raporunu ac/kapa. SADECE otomatik saatlik
    gonderimi etkiler - /api/paper/report-test (elle test) ve haftalik
    rapor bundan bagimsiz."""
    with scanner._DB_LOCK:
        conn = scanner.get_db_connection()
        try:
            conn.execute("UPDATE paper_account SET hourly_report_enabled = ? WHERE id = 1", (1 if enabled else 0,))
            conn.commit()
        finally:
            conn.close()


def set_index_scope(scope) -> bool:
    """Endeks kapsamini (BIST30/BIST100/ALL) degistirir - gecersiz bir deger
    sessizce REDDEDILIR (DB'ye hic yazilmaz, API tarafi zaten kendi SIKI
    dogrulamasini yapar), False doner. Gecerliyse yazilir, True doner.
    buy_criteria/sell_criteria/notify_criteria'nin HICBIRINE dokunmaz -
    bu AYRI bir boyut (HANGI skor etiketleri DEGIL, HANGI endeks)."""
    if scope not in PAPER_INDEX_SCOPE_OPTIONS:
        return False
    with scanner._DB_LOCK:
        conn = scanner.get_db_connection()
        try:
            conn.execute("UPDATE paper_account SET index_scope = ? WHERE id = 1", (scope,))
            conn.commit()
        finally:
            conn.close()
    return True
