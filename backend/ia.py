"""Hisse yorumu (yapay zeka) - 2026-12-10.

Yan paneldeki "AI Yorumu" butonunun is katmani. Taramanin o hisse icin zaten
hesapladigi satiri (skor, indikatorler, stop/hedef, isaret) ve skor gecmisini
Claude'a (Anthropic API) gonderip kisa bir Turkce teknik yorum alir.

Bagimlilik yonu: settings.py/admin.py'den FARKLI olarak projedeki HICBIR
modulu import ETMEZ (notification.py gibi yaprak modul). Veriyi bist_web.py
parametre olarak verir, bu dosya sadece prompt'u kurar ve API'yi cagirir.

Kurulum:
  - pip install anthropic   (requirements.txt'te)
  - ANTHROPIC_API_KEY ortam degiskeni (VPS'te systemd Environment= satiri).
    Lokalde `ant auth login` profili de olur - SDK ikisini de kendisi bulur.
  - Istege bagli: AI_MODEL (varsayilan claude-haiku-5-5 - 2026-12-11'de Opus 5.5'ten
    maliyet icin degistirildi), AI_EFFORT (varsayilan low).
Paket kurulu degilse ya da kimlik bilgisi yoksa ozellik sessizce devre disi
kalir, uygulamanin geri kalani etkilenmez.

Guvenlik/maliyet: model SADECE bizim verdigimiz sayilari yorumlar (haber/
fiyat uydurmasin diye sistem prompt'u bunu acikca yasaklar). Kullaniciya ait
hicbir kisisel bilgi gonderilmez - sadece hisse kodu ve tarama verileri.
Cagri basina maliyet bist_web.py'deki onbellekle sinirlanir (ayni hisse,
ayni tarama dongusu = tek cagri). Basarili yorumlar token/tahmini maliyetle
birlikte ai_comments tablosuna yazilir (bist_scanner.save_ai_comment) -
restart sonrasi da gosterilir, kullanim Yonetici Paneli'nde ozetlenir.
"""

import json
import math
import os
from datetime import datetime

try:
    import anthropic
except ImportError:  # paket kurulu degil -> ozellik kapali
    anthropic = None

AI_MODEL = os.environ.get("AI_MODEL") or "claude-haiku-5-5"
AI_EFFORT = os.environ.get("AI_EFFORT") or "low"

# Ret (refusal) durumunda API'nin ayni istegi baska modelde tekrar
# calistirmasi (server-side fallback) - sadece bunu destekleyen modellerde.
# Haiku 5.5'te yok: ret olursa kullaniciya "yorum uretmedi" mesaji doner.
_FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-fable-5-2", "claude-fable-5-1", "claude-sonnet-5-5"}
_FALLBACK_BETA = "server-side-fallback-2026-07-01"

MAX_TOKENS = 16000
# gunicorn --timeout 180: timeout x (max_retries+1) bunun altinda kalmali,
# yoksa worker oldurulur ve TUM bellek-ici state sifirlanir.
REQUEST_TIMEOUT_SECONDS = 60.0
MAX_RETRIES = 1
HISTORY_DAYS = 30

# Tahmini maliyet icin (USD / 1M token: giris, cikis). Burada olmayan bir
# model kullanilirsa (AI_MODEL degistirilirse ya da fallback baska modele
# giderse) maliyet hesaplanmaz, sadece token sayilari kaydedilir.
# Haiku 5.5: 100K token'a kadar olan prompt'larda $0.10/$0.50, ustunde
# $0.50/$2.50 (bizim prompt'lar birkac bin token, pratikte hep ilk kademe).
_PRICES_PER_MTOK = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-opus-5-5": (4.0, 20.0),
}
_LONG_PROMPT_PRICES_PER_MTOK = {
    "claude-haiku-5-5": (100_000, 0.50, 2.50),
}

DISCLAIMER = "Bu yorum yapay zeka tarafından tarama verilerinden üretilmiştir, yatırım tavsiyesi değildir."

# Prompt'a giden satir alanlari (birim aciklamalari sistem prompt'unda).
_ROW_FIELDS = (
    "ticker", "sector", "price", "daily", "d5", "m1", "y1",
    "score", "score_raw", "score_since", "signal_1d", "signal_macd",
    "rsi", "bb_percent", "adx", "rel_strength", "volume_ratio", "day_range_pos", "vol20",
    "day_stop", "day_target", "swing_stop", "swing_target",
    "bist30", "bist100", "sp500", "ndx100", "dow30",
    "ticker_flag", "ticker_note",
)

SYSTEM_PROMPT = """Sen Momentum Scanner uygulamasının teknik analiz yorumcususun. Kullanıcıya, seçtiği hisse için taramanın ürettiği verileri sade Türkçeyle yorumlarsın.

Kurallar:
- SADECE verilen JSON'daki sayıları kullan. Haber, bilanço, temel analiz, şirket hakkında genel bilgi ya da verilmeyen bir fiyat/seviye uydurma. Bir veri yoksa (null) ondan bahsetme.
- "Al", "sat", "kesin yükselir" gibi yatırım tavsiyesi ya da kehanet cümlesi kurma. Verilerin ne gösterdiğini ve nelere dikkat edilmesi gerektiğini anlat.
- Sonuna yasal uyarı ekleme, uygulama kendisi ekliyor.
- Düz metin yaz (Markdown başlığı, kalın yazı, tablo yok). En fazla 3 kısa paragraf, ardından "Dikkat:" satırıyla başlayan 2-4 maddelik ("- " ile) bir liste. Toplam 120-220 kelime.

Verilerin anlamı:
- score: Konfluens skoru etiketi. score_raw -5..+5 arası, 5 bileşenin toplamı: signal_1d (günlük EMA9/EMA21 trendi, AL/SAT/NOTR), signal_macd (MACD sinyali), rsi (>=55 +1, <=45 -1), bb_percent (Bollinger %B, 0-100; >=50 +1), rel_strength (hissenin günlük %'si eksi endeksin günlük %'si; >=0.5 +1, <=-0.5 -1). Etiketler: MUTLAK_AL (5), GUCLU_AL (4), AL (2-3), NOTR (-1..1), SAT (-3..-2), MUTLAK_SAT (<=-4). adx < 20 ise trend zayıf sayılır ve güçlü etiketler AL/SAT'a düşürülür.
- score_since: mevcut skorun ne zamandan beri değişmeden sürdüğü (TR saati).
- price: son fiyat. daily/d5/m1/y1: günlük, 5 günlük, 1 aylık, 1 yıllık % değişim.
- volume_ratio: bugünkü hacim / 20 günlük ortalama hacim. day_range_pos: fiyatın gün içi aralıktaki yeri (0 = gün dibi, 100 = gün tepesi). vol20: son 20 günün günlük getiri standart sapması (0.03 = %3).
- day_stop/day_target: ATR x1.5 tabanlı dar stop/hedef; swing_stop/swing_target: ATR x3 tabanlı geniş stop/hedef (hedef = stop mesafesi x3). Sinyal yönüne göre hesaplanır, NOTR'de yoktur.
- bist30/bist100 ya da sp500/ndx100/dow30: hissenin dahil olduğu endeksler.
- ticker_flag: kullanıcının işareti (GUVENILIR = güvenilir, SIKINTILI = sorunlu); ticker_note: kullanıcının notu. Varsa yorumda dikkate al.
- daily_score_history: son günlerin gün sonu skoru (tarih, skor, score_raw, fiyat), eskiden yeniye. Skorun istikrarlı mı yoksa sık sık mı değiştiğini buradan çıkar.
"""


def _clean(value):
    """NaN/inf -> None, float'lari makul hassasiyete yuvarla (token tasarrufu)."""
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return round(value, 4)
    return value


def summarize_score_history(history_rows, days: int = HISTORY_DAYS):
    """bist_scanner.get_score_history() satirlarindan (timestamp/score/score_raw/
    price) her gunun SON kaydini alip son `days` gunu dondurur - 5 dakikalik
    ham veriyi modele gondermek gereksiz pahali olurdu."""
    per_day = {}
    for r in history_rows:
        ts = r.get("timestamp") or ""
        if len(ts) < 10:
            continue
        per_day[ts[:10]] = r  # satirlar zaman sirali geldigi icin son kayit kalir
    out = []
    for day in sorted(per_day)[-days:]:
        r = per_day[day]
        out.append({
            "date": day,
            "score": r.get("score"),
            "score_raw": _clean(r.get("score_raw")),
            "price": _clean(r.get("price")),
        })
    return out


def build_prompt_payload(row: dict, market: str, history_rows) -> dict:
    data = {k: _clean(row.get(k)) for k in _ROW_FIELDS if row.get(k) is not None}
    data = {k: v for k, v in data.items() if v is not None}
    return {
        "market": "Borsa İstanbul" if market == "BIST" else "ABD (NYSE/Nasdaq)",
        "currency": "TL" if market == "BIST" else "USD",
        "as_of": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "stock": data,
        "daily_score_history": summarize_score_history(history_rows),
    }


_client = None


def _get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(timeout=REQUEST_TIMEOUT_SECONDS, max_retries=MAX_RETRIES)
    return _client


def is_available() -> bool:
    return anthropic is not None


def _credential_source():
    """Hangi kimlik bilgisinin kullanilacagi: "env" (ANTHROPIC_API_KEY - VPS),
    "profile" (lokalde `ant auth login` profili) ya da None. Sadece dosyanin
    VAR olduguna bakar, icerigini okumaz; profilin suresi dolmussa cagri
    yine kimlik hatasi verir (cozum: `ant auth login`)."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "env"
    config_dir = os.environ.get("ANTHROPIC_CONFIG_DIR") or os.path.expanduser("~/.config/anthropic")
    profile = os.environ.get("ANTHROPIC_PROFILE")
    if not profile:
        try:
            with open(os.path.join(config_dir, "active_config")) as f:
                profile = f.read().strip()
        except OSError:
            profile = None
    if profile and os.path.isfile(os.path.join(config_dir, "credentials", f"{profile}.json")):
        return "profile"
    return None


def get_status() -> dict:
    """Yonetici Paneli icin yapilandirma durumu - API'ye istek ATMAZ."""
    source = _credential_source()
    return {
        "package_installed": anthropic is not None,
        "key_configured": source is not None,
        "credential_source": source,
        "model": AI_MODEL,
        "effort": AI_EFFORT,
    }


def _usage_of(response) -> dict:
    usage = getattr(response, "usage", None)
    input_tokens = getattr(usage, "input_tokens", None) or 0
    output_tokens = getattr(usage, "output_tokens", None) or 0
    model = getattr(response, "model", None) or AI_MODEL
    price = _PRICES_PER_MTOK.get(model)
    long_tier = _LONG_PROMPT_PRICES_PER_MTOK.get(model)
    if long_tier and input_tokens > long_tier[0]:
        price = long_tier[1:]
    cost = None
    if price:
        cost = round((input_tokens * price[0] + output_tokens * price[1]) / 1_000_000, 6)
    return {"input_tokens": input_tokens, "output_tokens": output_tokens, "cost_usd": cost}


def generate_stock_comment(row: dict, market: str, history_rows) -> dict:
    """Hisse yorumu uretir. Donus: {"ok": bool, "text": str|None,
    "error": str|None, "model": str, "generated_at": str, "disclaimer": str,
    "usage": {input_tokens, output_tokens, cost_usd} (sadece API yanit verdiyse)}. Hicbir durumda
    exception firlatmaz - hata mesaji kullaniciya gosterilecek Turkce metindir,
    teknik detay sadece sunucu loguna (print) yazilir."""
    result = {"ok": False, "text": None, "error": None, "model": AI_MODEL,
              "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
              "disclaimer": DISCLAIMER}
    if anthropic is None:
        result["error"] = "Yapay zeka paketi (anthropic) sunucuda kurulu değil."
        return result

    payload = build_prompt_payload(row, market, history_rows)
    user_text = (
        f"{payload['stock'].get('ticker', '')} hissesini yorumla. Veriler:\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    kwargs = dict(
        model=AI_MODEL,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT,
        output_config={"effort": AI_EFFORT},
        messages=[{"role": "user", "content": user_text}],
    )

    try:
        client = _get_client()
        if AI_MODEL in _FALLBACK_MODELS:
            response = client.beta.messages.create(betas=[_FALLBACK_BETA], fallbacks="default", **kwargs)
        else:
            response = client.messages.create(**kwargs)
    except anthropic.AuthenticationError:
        print("ia: Anthropic kimlik dogrulamasi basarisiz (ANTHROPIC_API_KEY?)")
        result["error"] = "Yapay zeka servisi yapılandırılmamış (API anahtarı geçersiz ya da eksik)."
        return result
    except anthropic.RateLimitError:
        print("ia: Anthropic rate limit")
        result["error"] = "Yapay zeka servisi şu an yoğun, biraz sonra tekrar deneyin."
        return result
    except anthropic.APIStatusError as e:
        print(f"ia: Anthropic API hatasi {e.status_code}: {e.message}")
        result["error"] = "Yapay zeka servisi hata verdi, biraz sonra tekrar deneyin."
        return result
    except anthropic.APIConnectionError as e:
        print(f"ia: Anthropic baglanti hatasi: {e}")
        result["error"] = "Yapay zeka servisine bağlanılamadı."
        return result
    except anthropic.AnthropicError as e:  # kimlik bilgisi hic yok vb.
        print(f"ia: Anthropic hatasi: {e}")
        result["error"] = "Yapay zeka servisi yapılandırılmamış."
        return result

    result["model"] = getattr(response, "model", AI_MODEL) or AI_MODEL
    # Ret/bos yanitta da token harcanmis olabilir ama sadece basarili
    # yorumlar kaydedildigi icin usage yalnizca basari durumunda kullanilir.
    result["usage"] = _usage_of(response)
    if response.stop_reason == "refusal":
        result["error"] = "Model bu hisse için yorum üretmedi."
        return result

    text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text").strip()
    if not text:
        result["error"] = "Model boş yanıt döndürdü."
        return result
    if response.stop_reason == "max_tokens":
        text += " …"
    result["ok"] = True
    result["text"] = text
    return result
