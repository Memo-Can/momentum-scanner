"""ABD borsasi (S&P 500 + Nasdaq-100 + Dow 30) veri cekme katmani -
bist_market_data.py'nin ABD karsiligi (2026-12-08'de eklendi, bkz. CLAUDE.md
"ABD borsasi sekmesi"). Dogrudan calistirilmaz.

Bagimlilik yonu (dairesel import YOK): bu dosya backend/bist/'teki
bist_indicators.py (saf matematik), bist_scanner.py (app_settings/DB) ve
bist_market_data.py'yi (thread+retry altyapisi, ATR_DAY_MULT) TEK YONLU
import eder - onlar bu dosyayi HIC import ETMEZ.

BIST'ten FARKLAR:
- Hisse evreni Yahoo taramasi DEGIL, sabit endeks listeleri (asagida) -
  S&P 500 + Nasdaq-100 + Dow 30 birlesimi (~518 hisse).
- Hisse basina TEK Yahoo istegi (1 yillik gunluk mum) - BIST'teki ikinci
  istek (get_info) ABD'de GEREKSIZ: (1) .IS'deki bayat-fiyat sorunu ABD'de
  yok, gunluk mumun son satiri canli fiyati tasiyor; (2) sektor bilgisi
  listeyle birlikte sabit (US_SECTORS). Boylece ABD taramasi ~518 istek.
- RS kiyas endeksi S&P 500 (^GSPC), BIST100 DEGIL.
- Piyasa saatleri New York saat dilimine gore (yaz saati otomatik) +
  NYSE resmi tatilleri (bkz. is_us_market_open).
- Otomatik alim parametreleri (vol20 esigi, swing stop/hedef carpanlari)
  ABD backfill verisiyle yapilan ayri bir backtest'ten (2026-12-08, bkz.
  CLAUDE.md) - BIST'inkiler ABD'ye uygulanmaz.

Ticker formati Yahoo'nunki: "BRK-B" (nokta yerine tire).
"""

import os
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import yfinance as yf

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bist"))
import bist_indicators as indicators  # noqa: E402
import bist_market_data as market_data  # noqa: E402
import bist_scanner as scanner  # noqa: E402
import bist_yahoo as yahoo  # noqa: E402

US_REFRESH_SECONDS = scanner._app_settings["US_REFRESH_SECONDS"]
US_MARKET_TZ = ZoneInfo(scanner._app_settings["US_MARKET_TIMEZONE"])
US_MARKET_OPEN = (scanner._app_settings["US_MARKET_OPEN_HOUR"], scanner._app_settings["US_MARKET_OPEN_MINUTE"])
US_MARKET_CLOSE = (scanner._app_settings["US_MARKET_CLOSE_HOUR"], scanner._app_settings["US_MARKET_CLOSE_MINUTE"])

US_BENCHMARK_TICKER = "^GSPC"  # S&P 500 - goreceli guc (RS) kiyas bazi
# DB anahtar oneki: score_history/last_known_score/score_since/signal_log/
# ticker_flags tablolari ticker'a gore anahtarli ve BIST ile ORTAK - ABD
# hisseleri bu tablolarda "US:AAPL" olarak tutulur ki bir BIST koduyla
# (ileride) cakisma ihtimali sifir olsun. Ekranda/API'de onek GORUNMEZ.
US_KEY_PREFIX = "US:"

# --- Otomatik alim parametreleri (ABD backtest'i, 2026-12-08, bkz. CLAUDE.md) ---
# 1 yillik backfill (518 hisse, 7.390 GUCLU_AL/MUTLAK_AL gecisi, 15 islem gunu
# ufku, stop/hedef/SAT-sinyali/sure cikislari):
# - Stop genisligi: dar stop (ATR x1.5) kotu (ort. ~%0), genislestikce iyilesiyor;
#   x3 ile x4 arasi fark kucuk (%0.44 vs %0.51) - BIST'teki x3 korundu.
# - Hedef orani (R): x3 stop'ta R=1.5..4 neredeyse ayni (%0.40-0.44) - BIST'teki 3 korundu.
# - vol20 filtresi: BIST'in aksine ABD'de EN SAKIN ceyrek en IYI sonucu verdi
#   (Q1 %0.69, kazanma %46) - BIST esigi (%2.13) girislerin %59'unu elerdi.
#   Bu yuzden ABD'de filtre YOK (0).
# - ⚠️ Sinyal girisleri ayni donemde RASTGELE girislerden daha iyi DEGIL
#   (15 gun tut: sinyal %0.87, rastgele %0.99) - ABD'de otomatik alim bu
#   yuzden varsayilan KAPALI (paper_account_usd.auto_enabled=0).
US_ATR_SWING_MULT = 3.0
US_ATR_TARGET_R = 3.0
US_MIN_VOL20 = 0.0  # 0 = filtre yok
# Bilanco aciklamasina bu kadar takvim gunu (veya daha az) kala otomatik alim yapilmaz.
US_EARNINGS_BLACKOUT_DAYS = 2

# --- Hisse evreni (2026-12-08'de slickcharts.com'dan cekildi; S&P 500 listesi
# Wikipedia "List of S&P 500 companies" ile BIREBIR karsilastirildi - 503/503
# ayni). Sektorler: S&P uyeleri icin Wikipedia GICS sektoru, digerleri icin
# Yahoo sektoru - ikisi de BIST'teki kisa Turkce kodlara (TEKN/FINN/...)
# cevrildi. Endeksler ceyreklik (S&P/Dow duzensiz, Nasdaq-100 her Aralik)
# guncelleniyor - _check_us_index_lists_freshness() 95 gunu gecince uyarir. ---
US_INDEX_LISTS_VERIFIED_ON = "2026-12-08"

SP500_TICKERS = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "META", "AVGO", "TSLA", "LLY", "BRK-B",
    "WMT", "JPM", "V", "MU", "AMD", "XOM", "JNJ", "MA", "ABBV", "COST", "CSCO", "PLTR",
    "CVX", "KO", "PG", "PANW", "MRK", "HD", "GE", "UNH", "BAC", "INTC", "ORCL", "PM", "RTX",
    "MS", "TMO", "AMGN", "CAT", "CRWD", "IBM", "TXN", "AMAT", "ANET", "NFLX", "WFC", "LRCX",
    "LIN", "GS", "DIS", "GILD", "DELL", "AXP", "MCD", "VZ", "GEV", "C", "APH", "PEP",
    "WELL", "KLAC", "ABT", "NEE", "UNP", "DE", "TMUS", "BLK", "QCOM", "ADI", "PFE", "DHR",
    "COP", "SCHW", "TJX", "T", "ACN", "ISRG", "CB", "CRM", "LMT", "VRTX", "SPGI", "MRVL",
    "BMY", "PGR", "MO", "BA", "LOW", "APP", "ETN", "UBER", "ADP", "FTNT", "SBUX", "MCK",
    "PLD", "PH", "SYK", "NEM", "STX", "MDT", "CME", "SO", "WDC", "BKNG", "MAR", "ABNB",
    "CVS", "COF", "REGN", "MRNA", "SNDK", "DUK", "MRSH", "MPC", "GD", "EQIX", "ICE", "UPS",
    "MMM", "VLO", "HCA", "PSX", "WM", "BNY", "WAT", "BX", "CSX", "PWR", "GLW", "CMCSA",
    "WMB", "MSI", "HWM", "AMT", "TT", "EMR", "MNST", "USB", "ECL", "CTAS", "RCL", "NOW",
    "SHW", "PNC", "CEG", "MCO", "MDLZ", "ELV", "KKR", "TRV", "ADBE", "JCI", "HLT", "NOC",
    "TGT", "ITW", "CDNS", "CL", "EOG", "SNPS", "RSG", "DASH", "ORLY", "FCX", "NSC", "SPG",
    "AJG", "KMI", "HON", "FDX", "INTU", "URI", "AON", "GM", "CI", "SLB", "APD", "APO",
    "AEP", "GWW", "VRT", "COR", "ALL", "KMB", "TRGP", "NXPI", "TDG", "MPWR", "BSX", "HOOD",
    "PSA", "DLR", "DDOG", "ROST", "NDAQ", "CRH", "MET", "CAH", "AFL", "EW", "FAST", "TEL",
    "D", "NUE", "CMI", "BDX", "PCAR", "HPE", "BE", "OKE", "O", "IDXX", "GRMN", "TFC", "OXY",
    "CVNA", "SRE", "AME", "DAL", "AZO", "A", "XEL", "HUM", "HONA", "ETR", "VMRK", "LITE",
    "NKE", "FANG", "KEYS", "DVN", "KDP", "ADSK", "WAB", "LHX", "FERG", "CMG", "ROP", "F",
    "EBAY", "COHR", "VYLR", "PYPL", "BKR", "MSCI", "EXC", "VTR", "XYZ", "VEEV", "LYV",
    "YUM", "ED", "FITB", "CARR", "VST", "BIIB", "STT", "RKT", "TTWO", "IQV", "ROK", "AMP",
    "AIG", "PAYX", "SYY", "EL", "KR", "PRU", "WDAY", "FIX", "CBOE", "DHI", "WEC", "CBRE",
    "CIEN", "MLM", "CCL", "GEHC", "PEG", "SN", "OKTA", "P", "CCI", "ODFL", "HSY", "VMC",
    "HIG", "TER", "IBKR", "IR", "ACGL", "NTAP", "MTD", "RMD", "EXR", "ZTS", "UAL", "MCHP",
    "WTW", "SKYD", "STLD", "ILMN", "EQT", "IRM", "AWK", "PCG", "LH", "CNC", "AXON", "AEE",
    "ADM", "RJF", "NTRS", "ARES", "TDY", "DGX", "EXPE", "DG", "KHC", "CPAY", "VRSN", "OTIS",
    "ATO", "MTB", "FISV", "VLTO", "EME", "CINF", "WRB", "CTSH", "DTE", "HBAN", "DXCM",
    "TWLO", "HPQ", "DLTR", "ULTA", "FE", "ES", "DOV", "CNP", "PPG", "CHD", "ECHO", "DRI",
    "VICI", "PPL", "CASY", "EXPD", "FLEX", "CPRT", "HAL", "COIN", "VRSK", "WST", "OMC",
    "STE", "ON", "BRO", "GPN", "JBL", "EIX", "STZ", "CFG", "TPR", "INCY", "VTRS", "Q",
    "PHM", "HUBB", "CDW", "XYL", "PFG", "LVS", "RL", "FFIV", "LUV", "CMS", "RF", "WSM", "L",
    "TROW", "TSN", "PKG", "BBY", "JBHT", "SW", "NI", "PTC", "IFF", "BR", "EFX", "DOW",
    "SYF", "AMCR", "DD", "NRG", "ZBH", "FTV", "EVRG", "KEY", "EXE", "CHTR", "LNT", "FOXA",
    "RDDT", "TPL", "SBAC", "GEN", "FDXF", "SWKS", "FOX", "SNA", "LEN", "NDSN", "TSCO",
    "ROL", "HST", "ESS", "J", "GIS", "RVTY", "LYB", "BALL", "BG", "GPC", "IEX", "CF", "BEN",
    "IP", "CHRW", "TYL", "LDOS", "KIM", "MAS", "SWK", "CRL", "ALLE", "INVH", "FSLR", "HAS",
    "AKAM", "AIZ", "TKO", "ZBRA", "EG", "SMCI", "APA", "SOLV", "NVR", "WY", "SJM", "ERIE",
    "AVY", "DOC", "FICO", "BAX", "REG", "CLX", "MAA", "TXT", "BF-B", "CSGP", "FIS", "MKC",
    "GNRC", "IVZ", "PNW", "TRMB", "LII", "GDDY", "HII", "JKHY", "DPZ", "IT", "UDR", "FDS",
    "COO", "GL", "LULU", "PNR", "ALGN", "HRL", "UHS", "BXP", "DECK", "CPT", "DVA", "ALB",
    "NWSA", "FRT", "HSIC", "PODD", "AOS", "WYNN", "NCLH", "MGM", "APTV", "ARE", "MOS", "NWS",
]

NASDAQ100_TICKERS = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "SPCX", "GOOG", "META", "AVGO", "TSLA", "WMT",
    "MU", "AMD", "ASML", "COST", "CSCO", "PLTR", "PANW", "INTC", "AMGN", "CRWD", "TXN",
    "AMAT", "NFLX", "LRCX", "LIN", "GILD", "SHOP", "PEP", "KLAC", "TMUS", "QCOM", "ADI",
    "ARM", "ISRG", "VRTX", "MRVL", "APP", "ADP", "FTNT", "SBUX", "PDD", "STX", "WDC",
    "BKNG", "MAR", "ABNB", "REGN", "MRNA", "SNDK", "CSX", "CMCSA", "MNST", "CTAS", "CEG",
    "MDLZ", "ADBE", "CDNS", "SNPS", "DASH", "ORLY", "HON", "INTU", "MELI", "AEP", "NXPI",
    "MPWR", "DDOG", "ROST", "FAST", "PCAR", "IDXX", "CCEP", "XEL", "HONA", "LITE", "FANG",
    "KDP", "ADSK", "ROP", "TRI", "PYPL", "BKR", "EXC", "FER", "TTWO", "PAYX", "WDAY",
    "GEHC", "RKLB", "ODFL", "TER", "MCHP", "ALAB", "AXON", "DXCM", "MSTR", "NBIS", "CPRT",
    "CRWV", "ALNY",
]

DOW30_TICKERS = [
    "GS", "CAT", "AMGN", "MSFT", "V", "TRV", "UNH", "SHW", "HD", "AAPL", "JPM", "AXP",
    "GOOGL", "MCD", "IBM", "JNJ", "AMZN", "HON", "CVX", "MMM", "CRM", "PG", "BA", "MRK",
    "DIS", "NVDA", "WMT", "CSCO", "KO", "NKE",
]

US_SECTORS = {
    "AAPL": "TEKN", "MSFT": "TEKN", "NVDA": "TEKN", "AMZN": "TUKC", "GOOGL": "ILET", "GOOG":
    "ILET", "META": "ILET", "AVGO": "TEKN", "TSLA": "TUKC", "LLY": "SAGL", "BRK-B": "FINN",
    "WMT": "TUKD", "JPM": "FINN", "V": "FINN", "MU": "TEKN", "AMD": "TEKN", "XOM": "ENRJ",
    "JNJ": "SAGL", "MA": "FINN", "ABBV": "SAGL", "COST": "TUKD", "CSCO": "TEKN", "PLTR":
    "TEKN", "CVX": "ENRJ", "KO": "TUKD", "PG": "TUKD", "PANW": "TEKN", "MRK": "SAGL", "HD":
    "TUKC", "GE": "SANY", "UNH": "SAGL", "BAC": "FINN", "INTC": "TEKN", "ORCL": "TEKN",
    "PM": "TUKD", "RTX": "SANY", "MS": "FINN", "TMO": "SAGL", "AMGN": "SAGL", "CAT": "SANY",
    "CRWD": "TEKN", "IBM": "TEKN", "TXN": "TEKN", "AMAT": "TEKN", "ANET": "TEKN", "NFLX":
    "ILET", "WFC": "FINN", "LRCX": "TEKN", "LIN": "MALZ", "GS": "FINN", "DIS": "ILET",
    "GILD": "SAGL", "DELL": "TEKN", "AXP": "FINN", "MCD": "TUKC", "VZ": "ILET", "GEV":
    "SANY", "C": "FINN", "APH": "TEKN", "PEP": "TUKD", "WELL": "GYO", "KLAC": "TEKN", "ABT":
    "SAGL", "NEE": "KAMU", "UNP": "SANY", "DE": "SANY", "TMUS": "ILET", "BLK": "FINN",
    "QCOM": "TEKN", "ADI": "TEKN", "PFE": "SAGL", "DHR": "SAGL", "COP": "ENRJ", "SCHW":
    "FINN", "TJX": "TUKC", "T": "ILET", "ACN": "TEKN", "ISRG": "SAGL", "CB": "FINN", "CRM":
    "TEKN", "LMT": "SANY", "VRTX": "SAGL", "SPGI": "FINN", "MRVL": "TEKN", "BMY": "SAGL",
    "PGR": "FINN", "MO": "TUKD", "BA": "SANY", "LOW": "TUKC", "APP": "ILET", "ETN": "SANY",
    "UBER": "SANY", "ADP": "SANY", "FTNT": "TEKN", "SBUX": "TUKC", "MCK": "SAGL", "PLD":
    "GYO", "PH": "SANY", "SYK": "SAGL", "NEM": "MALZ", "STX": "TEKN", "MDT": "SAGL", "CME":
    "FINN", "SO": "KAMU", "WDC": "TEKN", "BKNG": "TUKC", "MAR": "TUKC", "ABNB": "TUKC",
    "CVS": "SAGL", "COF": "FINN", "REGN": "SAGL", "MRNA": "SAGL", "SNDK": "TEKN", "DUK":
    "KAMU", "MRSH": "FINN", "MPC": "ENRJ", "GD": "SANY", "EQIX": "GYO", "ICE": "FINN",
    "UPS": "SANY", "MMM": "SANY", "VLO": "ENRJ", "HCA": "SAGL", "PSX": "ENRJ", "WM": "SANY",
    "BNY": "FINN", "WAT": "SAGL", "BX": "FINN", "CSX": "SANY", "PWR": "SANY", "GLW": "TEKN",
    "CMCSA": "ILET", "WMB": "ENRJ", "MSI": "TEKN", "HWM": "SANY", "AMT": "GYO", "TT":
    "SANY", "EMR": "SANY", "MNST": "TUKD", "USB": "FINN", "ECL": "MALZ", "CTAS": "SANY",
    "RCL": "TUKC", "NOW": "TEKN", "SHW": "MALZ", "PNC": "FINN", "CEG": "KAMU", "MCO":
    "FINN", "MDLZ": "TUKD", "ELV": "SAGL", "KKR": "FINN", "TRV": "FINN", "ADBE": "TEKN",
    "JCI": "SANY", "HLT": "TUKC", "NOC": "SANY", "TGT": "TUKD", "ITW": "SANY", "CDNS":
    "TEKN", "CL": "TUKD", "EOG": "ENRJ", "SNPS": "TEKN", "RSG": "SANY", "DASH": "TUKC",
    "ORLY": "TUKC", "FCX": "MALZ", "NSC": "SANY", "SPG": "GYO", "AJG": "FINN", "KMI":
    "ENRJ", "HON": "SANY", "FDX": "SANY", "INTU": "TEKN", "URI": "SANY", "AON": "FINN",
    "GM": "TUKC", "CI": "SAGL", "SLB": "ENRJ", "APD": "MALZ", "APO": "FINN", "AEP": "KAMU",
    "GWW": "SANY", "VRT": "SANY", "COR": "SAGL", "ALL": "FINN", "KMB": "TUKD", "TRGP":
    "ENRJ", "NXPI": "TEKN", "TDG": "SANY", "MPWR": "TEKN", "BSX": "SAGL", "HOOD": "FINN",
    "PSA": "GYO", "DLR": "GYO", "DDOG": "TEKN", "ROST": "TUKC", "NDAQ": "FINN", "CRH":
    "MALZ", "MET": "FINN", "CAH": "SAGL", "AFL": "FINN", "EW": "SAGL", "FAST": "SANY",
    "TEL": "TEKN", "D": "KAMU", "NUE": "MALZ", "CMI": "SANY", "BDX": "SAGL", "PCAR": "SANY",
    "HPE": "TEKN", "BE": "SANY", "OKE": "ENRJ", "O": "GYO", "IDXX": "SAGL", "GRMN": "TUKC",
    "TFC": "FINN", "OXY": "ENRJ", "CVNA": "TUKC", "SRE": "KAMU", "AME": "SANY", "DAL":
    "SANY", "AZO": "TUKC", "A": "SAGL", "XEL": "KAMU", "HUM": "SAGL", "HONA": "SANY", "ETR":
    "KAMU", "VMRK": "GYO", "LITE": "TEKN", "NKE": "TUKC", "FANG": "ENRJ", "KEYS": "TEKN",
    "DVN": "ENRJ", "KDP": "TUKD", "ADSK": "TEKN", "WAB": "SANY", "LHX": "SANY", "FERG":
    "SANY", "CMG": "TUKC", "ROP": "TEKN", "F": "TUKC", "EBAY": "TUKC", "COHR": "TEKN",
    "VYLR": "TUKD", "PYPL": "FINN", "BKR": "ENRJ", "MSCI": "FINN", "EXC": "KAMU", "VTR":
    "GYO", "XYZ": "FINN", "VEEV": "SAGL", "LYV": "ILET", "YUM": "TUKC", "ED": "KAMU",
    "FITB": "FINN", "CARR": "SANY", "VST": "KAMU", "BIIB": "SAGL", "STT": "FINN", "RKT":
    "FINN", "TTWO": "ILET", "IQV": "SAGL", "ROK": "SANY", "AMP": "FINN", "AIG": "FINN",
    "PAYX": "SANY", "SYY": "TUKD", "EL": "TUKD", "KR": "TUKD", "PRU": "FINN", "WDAY":
    "TEKN", "FIX": "SANY", "CBOE": "FINN", "DHI": "TUKC", "WEC": "KAMU", "CBRE": "GYO",
    "CIEN": "TEKN", "MLM": "MALZ", "CCL": "TUKC", "GEHC": "SAGL", "PEG": "KAMU", "SN":
    "TUKC", "OKTA": "TEKN", "P": "TEKN", "CCI": "GYO", "ODFL": "SANY", "HSY": "TUKD", "VMC":
    "MALZ", "HIG": "FINN", "TER": "TEKN", "IBKR": "FINN", "IR": "SANY", "ACGL": "FINN",
    "NTAP": "TEKN", "MTD": "SAGL", "RMD": "SAGL", "EXR": "GYO", "ZTS": "SAGL", "UAL":
    "SANY", "MCHP": "TEKN", "WTW": "FINN", "SKYD": "ILET", "STLD": "MALZ", "ILMN": "SAGL",
    "EQT": "ENRJ", "IRM": "GYO", "AWK": "KAMU", "PCG": "KAMU", "LH": "SAGL", "CNC": "SAGL",
    "AXON": "SANY", "AEE": "KAMU", "ADM": "TUKD", "RJF": "FINN", "NTRS": "FINN", "ARES":
    "FINN", "TDY": "TEKN", "DGX": "SAGL", "EXPE": "TUKC", "DG": "TUKD", "KHC": "TUKD",
    "CPAY": "FINN", "VRSN": "TEKN", "OTIS": "SANY", "ATO": "KAMU", "MTB": "FINN", "FISV":
    "FINN", "VLTO": "SANY", "EME": "SANY", "CINF": "FINN", "WRB": "FINN", "CTSH": "TEKN",
    "DTE": "KAMU", "HBAN": "FINN", "DXCM": "SAGL", "TWLO": "TEKN", "HPQ": "TEKN", "DLTR":
    "TUKD", "ULTA": "TUKC", "FE": "KAMU", "ES": "KAMU", "DOV": "SANY", "CNP": "KAMU", "PPG":
    "MALZ", "CHD": "TUKD", "ECHO": "ILET", "DRI": "TUKC", "VICI": "GYO", "PPL": "KAMU",
    "CASY": "TUKD", "EXPD": "SANY", "FLEX": "TEKN", "CPRT": "SANY", "HAL": "ENRJ", "COIN":
    "FINN", "VRSK": "SANY", "WST": "SAGL", "OMC": "ILET", "STE": "SAGL", "ON": "TEKN",
    "BRO": "FINN", "GPN": "FINN", "JBL": "TEKN", "EIX": "KAMU", "STZ": "TUKD", "CFG":
    "FINN", "TPR": "TUKC", "INCY": "SAGL", "VTRS": "SAGL", "Q": "TEKN", "PHM": "TUKC",
    "HUBB": "SANY", "CDW": "TEKN", "XYL": "SANY", "PFG": "FINN", "LVS": "TUKC", "RL":
    "TUKC", "FFIV": "TEKN", "LUV": "SANY", "CMS": "KAMU", "RF": "FINN", "WSM": "TUKC", "L":
    "FINN", "TROW": "FINN", "TSN": "TUKD", "PKG": "MALZ", "BBY": "TUKC", "JBHT": "SANY",
    "SW": "MALZ", "NI": "KAMU", "PTC": "TEKN", "IFF": "MALZ", "BR": "SANY", "EFX": "SANY",
    "DOW": "MALZ", "SYF": "FINN", "AMCR": "MALZ", "DD": "SANY", "NRG": "KAMU", "ZBH":
    "SAGL", "FTV": "SANY", "EVRG": "KAMU", "KEY": "FINN", "EXE": "ENRJ", "CHTR": "ILET",
    "LNT": "KAMU", "FOXA": "ILET", "RDDT": "ILET", "TPL": "ENRJ", "SBAC": "GYO", "GEN":
    "TEKN", "FDXF": "SANY", "SWKS": "TEKN", "FOX": "ILET", "SNA": "SANY", "LEN": "TUKC",
    "NDSN": "SANY", "TSCO": "TUKC", "ROL": "SANY", "HST": "GYO", "ESS": "GYO", "J": "SANY",
    "GIS": "TUKD", "RVTY": "SAGL", "LYB": "MALZ", "BALL": "MALZ", "BG": "TUKD", "GPC":
    "TUKC", "IEX": "SANY", "CF": "MALZ", "BEN": "FINN", "IP": "MALZ", "CHRW": "SANY", "TYL":
    "TEKN", "LDOS": "SANY", "KIM": "GYO", "MAS": "SANY", "SWK": "SANY", "CRL": "SAGL",
    "ALLE": "SANY", "INVH": "GYO", "FSLR": "TEKN", "HAS": "TUKC", "AKAM": "TEKN", "AIZ":
    "FINN", "TKO": "ILET", "ZBRA": "TEKN", "EG": "FINN", "SMCI": "TEKN", "APA": "ENRJ",
    "SOLV": "SAGL", "NVR": "TUKC", "WY": "GYO", "SJM": "TUKD", "ERIE": "FINN", "AVY":
    "MALZ", "DOC": "GYO", "FICO": "TEKN", "BAX": "SAGL", "REG": "GYO", "CLX": "TUKD", "MAA":
    "GYO", "TXT": "SANY", "BF-B": "TUKD", "CSGP": "GYO", "FIS": "FINN", "MKC": "TUKD",
    "GNRC": "SANY", "IVZ": "FINN", "PNW": "KAMU", "TRMB": "TEKN", "LII": "SANY", "GDDY":
    "TEKN", "HII": "SANY", "JKHY": "FINN", "DPZ": "TUKC", "IT": "TEKN", "UDR": "GYO", "FDS":
    "FINN", "COO": "SAGL", "GL": "FINN", "LULU": "TUKC", "PNR": "SANY", "ALGN": "SAGL",
    "HRL": "TUKD", "UHS": "SAGL", "BXP": "GYO", "DECK": "TUKC", "CPT": "GYO", "DVA": "SAGL",
    "ALB": "MALZ", "NWSA": "ILET", "FRT": "GYO", "HSIC": "SAGL", "PODD": "SAGL", "AOS":
    "SANY", "WYNN": "TUKC", "NCLH": "TUKC", "MGM": "TUKC", "APTV": "TUKC", "ARE": "GYO",
    "MOS": "MALZ", "NWS": "ILET", "SPCX": "SANY", "ASML": "TEKN", "SHOP": "TEKN", "ARM":
    "TEKN", "PDD": "TUKC", "MELI": "TUKC", "CCEP": "TUKD", "TRI": "SANY", "FER": "SANY",
    "RKLB": "SANY", "ALAB": "TEKN", "MSTR": "TEKN", "NBIS": "ILET", "CRWV": "TEKN", "ALNY":
    "SAGL",
}

US_TICKERS = list(dict.fromkeys(SP500_TICKERS + NASDAQ100_TICKERS + DOW30_TICKERS))
_SP500_SET = set(SP500_TICKERS)
_NASDAQ100_SET = set(NASDAQ100_TICKERS)
_DOW30_SET = set(DOW30_TICKERS)


def index_flags(ticker: str) -> dict:
    """Bir ABD hissesinin endeks uyelikleri - BIST'teki bist30/bist100
    bayraklarinin karsiligi. Dow 30'un bir kismi Nasdaq-100'de degil
    (BIST30 ⊆ BIST100 gibi bir icice gecme YOK), bu yuzden uc ayri bayrak."""
    return {
        "dow30": ticker in _DOW30_SET,
        "ndx100": ticker in _NASDAQ100_SET,
        "sp500": ticker in _SP500_SET,
    }


def _check_us_index_lists_freshness() -> None:
    """BIST'teki _check_index_lists_freshness() ile AYNI hatirlatici -
    listeleri OTOMATIK guncellemez, sadece servis (re)basladiginda uyarir."""
    try:
        verified = datetime.strptime(US_INDEX_LISTS_VERIFIED_ON, "%Y-%m-%d")
    except ValueError:
        return
    age = (datetime.now() - verified).days
    if age >= 95:
        print(
            f"[UYARI] ABD endeks listeleri (S&P 500/Nasdaq-100/Dow 30) {age} gundur "
            "dogrulanmadi - us_market_data.py'deki listeleri guncelleyip "
            "US_INDEX_LISTS_VERIFIED_ON'u bugune cekin."
        )


_check_us_index_lists_freshness()


# --- Piyasa takvimi (NYSE) ---

def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _easter(year: int) -> date:
    # Anonymous Gregorian algoritmasi
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _observed(d: date) -> date:
    """Hafta sonuna denk gelen sabit tarihli tatil: Cumartesi -> Cuma,
    Pazar -> Pazartesi (NYSE kurali)."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays(year: int) -> set:
    """NYSE'nin tam gun kapali oldugu resmi tatiller. Yarim gunler (Sukran
    Gunu sonrasi Cuma vb.) tam gun acik sayilir - zararsiz, o gun Yahoo
    zaten kapanis fiyatini dondurur."""
    days = {
        _nth_weekday(year, 1, 0, 3),   # Martin Luther King Jr. Gunu
        _nth_weekday(year, 2, 0, 3),   # Washington'un Dogum Gunu
        _easter(year) - timedelta(days=2),  # Kutsal Cuma
        _last_weekday(year, 5, 0),     # Anma Gunu
        _observed(date(year, 6, 19)),  # Juneteenth
        _observed(date(year, 7, 4)),   # Bagimsizlik Gunu
        _nth_weekday(year, 9, 0, 1),   # Isci Bayrami
        _nth_weekday(year, 11, 3, 4),  # Sukran Gunu
        _observed(date(year, 12, 25)),  # Noel
    }
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:  # Cumartesi'ye denk gelirse onceki Cuma (yil sonu) TATIL SAYILMAZ - NYSE kurali
        days.add(_observed(new_year))
    return days


def is_us_market_open(now=None) -> bool:
    """New York saatiyle hafta ici 09:30-16:00 (app_settings.json'daki
    US_MARKET_*) ve NYSE tatili degilse True. Turkiye saatiyle yazin
    16:30-23:00, kisin 17:30-00:00 - yaz saati gecisini ZoneInfo kendisi
    halleder. `now` test icin verilebilir (naif ise yerel saat kabul edilir)."""
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    ny = now.astimezone(US_MARKET_TZ)
    if ny.weekday() >= 5 or ny.date() in nyse_holidays(ny.year):
        return False
    open_t = ny.replace(hour=US_MARKET_OPEN[0], minute=US_MARKET_OPEN[1], second=0, microsecond=0)
    close_t = ny.replace(hour=US_MARKET_CLOSE[0], minute=US_MARKET_CLOSE[1], second=0, microsecond=0)
    return open_t <= ny <= close_t


# --- Kiyas endeksi (S&P 500) ---

_us_benchmark_cache = {}  # "pct" -> (fetched_at, daily_pct)


def get_us_benchmark_daily_pct():
    """S&P 500'un gunluk % degisimi - market_data.get_benchmark_daily_pct()
    ile AYNI desen (tarama dongusu basina TEK istek, onbellekli)."""
    cached = _us_benchmark_cache.get("pct")
    if cached and time.time() - cached[0] < US_REFRESH_SECONDS - 5:
        return cached[1]
    if yahoo.paused():
        return cached[1] if cached else None
    pct = None
    try:
        hist = yf.Ticker(US_BENCHMARK_TICKER).history(period="5d", interval="1d", auto_adjust=False)
        if len(hist) >= 2:
            pct = indicators.pct_change(float(hist["Close"].iloc[-1]), float(hist["Close"].iloc[-2]))
            if pct != pct:
                pct = None
    except Exception as e:
        if yahoo.note_error(e):
            return cached[1] if cached else None
        pct = None
    _us_benchmark_cache["pct"] = (time.time(), pct)
    return pct


# --- Hisse satiri ---

def fetch_row_us(ticker: str):
    """bist_market_data.fetch_row()'un ABD karsiligi - AYNI alanlari
    (frontend tablo/grafik kodu iki piyasada da ayni calissin diye) TEK bir
    Yahoo istegiyle (1 yillik gunluk mum) uretir. Basarisizsa None."""
    if yahoo.paused():
        return None
    try:
        hist = yf.Ticker(ticker).history(period="1y", interval="1d", auto_adjust=False)
        if hist.empty or len(hist) < 2:
            return None
        # Grafik bu onbellekten okur (bkz. bist_yahoo.py) - ek Yahoo istegi yok.
        yahoo.store_history(ticker, hist, market_open=is_us_market_open())
        closes = hist["Close"]
        current_price = float(closes.iloc[-1])
        prev_close = float(closes.iloc[-2])
        daily_pct = indicators.pct_change(current_price, prev_close)

        d5_pct = indicators.rolling_pct_change(closes, current_price, market_data.WEEKLY_LOOKBACK_DAYS)
        m1_pct = indicators.rolling_pct_change(closes, current_price, market_data.MONTHLY_LOOKBACK_DAYS)
        y1_pct = indicators.rolling_pct_change(closes, current_price, market_data.YEARLY_LOOKBACK_DAYS)

        signal_1d = indicators.ema_trend_signal(closes)
        signal_macd = indicators.macd_signal(closes)
        rsi_val = indicators.rsi(closes)
        bb_percent = indicators.bollinger_percent_b(closes)
        adx_val = indicators.adx(hist)

        benchmark_pct = get_us_benchmark_daily_pct()
        rel_strength = (
            daily_pct - benchmark_pct if (daily_pct == daily_pct and benchmark_pct is not None) else float("nan")
        )
        score_raw = indicators.confluence_score_raw(signal_1d, signal_macd, rsi_val, bb_percent, rel_strength)
        score = indicators.confluence_label(signal_1d, signal_macd, rsi_val, bb_percent, adx_val, rel_strength)

        atr_val = indicators.atr(hist)
        daily_returns = closes.pct_change().tail(20)
        vol20 = float(daily_returns.std()) if len(daily_returns.dropna()) >= 10 else float("nan")
        trade_direction = (
            "AL" if score in ("AL", "GUCLU_AL", "MUTLAK_AL")
            else "SAT" if score in ("SAT", "GUCLU_SAT", "MUTLAK_SAT")
            else None
        )
        day_stop, day_target = indicators.stop_target_levels(
            current_price, atr_val, trade_direction, market_data.ATR_DAY_MULT, US_ATR_TARGET_R
        )
        swing_stop, swing_target = indicators.stop_target_levels(
            current_price, atr_val, trade_direction, US_ATR_SWING_MULT, US_ATR_TARGET_R
        )

        # Hacim orani / gun ici pozisyon - get_info() yerine gunluk mumdan
        # (bugunku mum canli guncelleniyor).
        volumes = hist["Volume"]
        avg_volume = float(volumes.iloc[-11:-1].mean()) if len(volumes) >= 11 else float("nan")
        today_volume = float(volumes.iloc[-1])
        volume_ratio = (today_volume / avg_volume) if avg_volume and avg_volume == avg_volume else float("nan")
        day_high = float(hist["High"].iloc[-1])
        day_low = float(hist["Low"].iloc[-1])
        day_range_pos = (
            (current_price - day_low) / (day_high - day_low) * 100 if day_high != day_low else float("nan")
        )

        return {
            "ticker": ticker,
            "sector": US_SECTORS.get(ticker, "-"),
            "price": current_price,
            "daily": daily_pct,
            "d5": d5_pct,
            "m1": m1_pct,
            "y1": y1_pct,
            "signal_1d": signal_1d,
            "signal_macd": signal_macd,
            "score": score,
            "score_raw": score_raw,
            "rsi": rsi_val,
            "bb_percent": bb_percent,
            "adx": adx_val,
            "rel_strength": rel_strength,
            "day_stop": day_stop,
            "day_target": day_target,
            "swing_stop": swing_stop,
            "swing_target": swing_target,
            "volume_ratio": volume_ratio,
            "day_range_pos": day_range_pos,
            "vol20": vol20,
        }
    except Exception as e:
        yahoo.note_error(e)
        return None


def fetch_us_rows(tickers, max_workers: int = 8):
    """BIST'in fetch_with_retry()'i (backoff'lu retry) - ABD satir
    fonksiyonuyla. BIST'ten daha az thread (8): hisse basina istek sayisi
    zaten yarisi ama toplam hisse sayisi daha fazla."""
    return market_data.fetch_with_retry(tickers, max_workers=max_workers, fetch_fn=fetch_row_us)


# --- Bilanco takvimi (otomatik alim filtresi) ---

_earnings_cache = {}  # ticker -> (cache_gunu "YYYY-MM-DD", [date, ...])


def upcoming_earnings_dates(ticker: str):
    """Hissenin yaklasan bilanco tarih(ler)i - Yahoo'nun takvim verisinden,
    gunde EN FAZLA bir kez cekilir. SADECE otomatik alim ADAYLARI icin
    cagrilir (dongu basina birkac istek), tum evren icin DEGIL. Hata/veri
    yoksa bos liste."""
    today = datetime.now().strftime("%Y-%m-%d")
    cached = _earnings_cache.get(ticker)
    if cached and cached[0] == today:
        return cached[1]
    if yahoo.paused():
        # Bugune ait kayit YAZILMAZ - duraklatma bitince tekrar denenir.
        return cached[1] if cached else []
    dates = []
    try:
        cal = yf.Ticker(ticker).calendar or {}
        for d in cal.get("Earnings Date") or []:
            if isinstance(d, datetime):
                d = d.date()
            if isinstance(d, date):
                dates.append(d)
    except Exception as e:
        if yahoo.note_error(e):
            return cached[1] if cached else []
        dates = []
    _earnings_cache[ticker] = (today, dates)
    return dates


def has_earnings_soon(ticker: str, days: int = US_EARNINGS_BLACKOUT_DAYS) -> bool:
    """Bugun dahil `days` takvim gunu icinde bilanco var mi. Bilinmiyorsa
    False (alim engellenmez - veri yoklugu stratejiyi durdurmasin)."""
    today = datetime.now(US_MARKET_TZ).date()
    return any(0 <= (d - today).days <= days for d in upcoming_earnings_dates(ticker))
