import html
import json
import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

try:
    from google import genai
except ImportError:
    genai = None


# =============================================================================
# 1. AYARLAR, PORTFOY VE OZEL IZLEME LISTESI
# =============================================================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = "gemini-3.5-flash-lite"

HAFIZA_DOSYASI = "gonderilenler.json"
TURKIYE_SAATI = timezone(timedelta(hours=3))

# Tarama ve risk filtreleri
MIN_GUNLUK_HACIM_TL = 5_000_000        # 5 Milyon TL
MIN_PIYASA_DEGERI_TL = 500_000_000     # 500 Milyon TL
SIG_HACIM_UYARI_ESIGI = 25_000_000     # Elenmez, Telegram'da uyari notu duser
MAX_HISSE_FIYATI_TL = 1_500.0          # Tek lot ust siniri (DOCO tipi hisseleri eler)
SINYAL_SOGUMA_GUN = 5                  # Ayni hisse kac gun tekrar sinyal atmasin
MAX_GUNLUK_PRIM_YUZDE = 7.5            # Tavana yaklasmis gec kalinmis hisseyi eler
MIN_GUNLUK_DEGISIM_YUZDE = -2.0        # Gun ici sert satis baskisindaki hisseyi eler
MAX_SEANS_ICI_SINYAL = 5               # Tek calistirmada en fazla yeni sinyal

# Risk bazli lot hesabi
ISLEM_BASI_MAX_RISK_TL = 300.0         # Stop olursa goze alinan en yuksek zarar (TL)
ISLEM_BASI_MAX_BUTCE_TL = 3_000.0      # Tek trade pozisyonu icin tavan tutar (TL)

# Portfoy koruma kurallari
STOP_LOSS_YUZDE = 6.0                  # Sabit zarar kes (%)
IZ_SUREN_STOP_YUZDE = 7.0              # +%10 kar sonrasi zirveden dusus uyarisi (%)

# Guncel 8 hisseli portfoy (cekirdek = uzun vade, trade = kisa vadeli kuralli islem)
PORTFOY = {
    "CCOLA": {"adet": 19,  "maliyet": 80.650,  "tip": "cekirdek"},
    "CELHA": {"adet": 18,  "maliyet": 31.968,  "tip": "trade"},
    "ENJSA": {"adet": 37,  "maliyet": 100.900, "tip": "cekirdek"},
    "KTLEV": {"adet": 300, "maliyet": 14.320,  "tip": "trade"},
    "MPARK": {"adet": 11,  "maliyet": 446.000, "tip": "cekirdek"},
    "PCILT": {"adet": 200, "maliyet": 27.322,  "tip": "cekirdek"},
    "PGSUS": {"adet": 10,  "maliyet": 153.400, "tip": "cekirdek"},
    "THYAO": {"adet": 9,   "maliyet": 322.750, "tip": "cekirdek"},
}

# Portfoy disi ozel kirilim + KAP izleme listesi
IZLEME_LISTESI = {
    "ATATP": {
        "hedef_kirilim": 181.00,
        "min_rvol": 1.30,
        "not": "EMA200 üzeri hacimli trend dönüşü",
    },
}

# (kelimeler, etiket, puan_etkisi, direkt_ele)
KIRMIZI_BAYRAK_KURALLARI = [
    (
        ["işlem yasağı", "yapay piyasa", "piyasa dolandırıcılığı", "suç duyurusu", "idari para cezası", "spk cezası"],
        "SPK / İşlem Yasağı",
        -10,
        True,
    ),
    (
        ["vbts", "brüt takas", "tek fiyat", "emir paketi", "kredili işlem yasağı"],
        "VBTS / Tedbir Haberi",
        -8,
        True,
    ),
    (
        ["yakın izleme", "gözaltı pazarı", "konkordato", "iflas"],
        "Yakın İzleme / Konkordato",
        -10,
        True,
    ),
    (
        ["bedelli sermaye", "bedelli artırım"],
        "Bedelli Sermaye Artırımı",
        -6,
        False,
    ),
    (
        ["pay satış", "hisse satışı", "ortak satışı", "işlem gören tipe dönüşüm"],
        "Ortak/Pay Satış Baskısı",
        -5,
        False,
    ),
    (
        ["zarar açıkladı", "net zarar"],
        "Zarar Bilançosu Haberi",
        -4,
        False,
    ),
]

OLUMLU_KAP_KURALLARI = [
    (["yeni iş ilişkisi", "ihale kazandı", "sözleşme imzaladı", "sipariş aldı", "anlaşma imzaladı"], "Yeni İş / İhale"),
    (["temettü", "kâr payı", "kar payı"], "Temettü / Kâr Payı"),
    (["pay geri alım", "geri alım programı", "payların geri alınması"], "Pay Geri Alımı"),
    (["bedelsiz sermaye", "bedelsiz artırım"], "Bedelsiz Sermaye"),
    (["net kârını artırdı", "rekor kâr", "bilanço açıkladı", "finansal sonuçlar"], "Bilanço / Kâr Haberi"),
]

YALANLAMA_KELIMELERI = [
    "yalanladı",
    "yalanlandı",
    "asılsız",
    "iptal edildi",
    "reddedildi",
    "gerçeği yansıtmamaktadır",
    "kaldırıldı",
    "sona erdi",
]

GUVENILIR_KAYNAKLAR = [
    "kap",
    "foreks",
    "bloomberg",
    "ekonomim",
    "investing",
    "matriks",
    "dünya",
    "reuters",
    "anadolu ajansı",
    "ntv",
    "paragaranti",
    "midas",
    "rotatborsa",
    "rotaborsa",
]

TV_SCAN_URL = "https://scanner.tradingview.com/turkey/scan"
TV_COLUMNS = [
    "name",
    "description",
    "sector",
    "industry",
    "close",
    "open",
    "high",
    "low",
    "change",
    "volume",
    "market_cap_basic",
    "ATR",
    "RSI",
    "ADX",
    "ADX+DI",
    "ADX-DI",
    "EMA20",
    "EMA50",
    "EMA200",
    "Perf.W",
    "Perf.1M",
    "ChaikinMoneyFlow",
    "MoneyFlow",
    "relative_volume_10d_calc",
    "relative_volume_10d_calc|60",
    "price_earnings_ttm",
    "enterprise_value_ebitda_ttm",
    "price_book_ratio",
    "return_on_equity",
    "operating_margin_ttm",
    "debt_to_equity",
    "current_ratio",
    "total_revenue_yoy_growth_ttm",
    "float_shares_outstanding",
    "total_shares_outstanding_fundamental",
]


# =============================================================================
# 2. YARDIMCI FONKSIYONLAR (ZAMAN, METIN, HAFIZA, TELEGRAM)
# =============================================================================
def simdi_tsi():
    return datetime.now(TURKIYE_SAATI)


def sayi(deger, varsayilan=0.0):
    try:
        if deger is None:
            return varsayilan
        return float(deger)
    except (TypeError, ValueError):
        return varsayilan


def tr_kucult(metin):
    if not metin:
        return ""
    return metin.replace("İ", "i").replace("I", "ı").lower()


def sirket_kisa_adi_cikar(aciklama, sembol):
    if not aciklama:
        return ""
    temiz = re.sub(r"[^A-Za-zÇĞİÖŞÜçğıöşü0-9\s]", " ", aciklama)
    durak_kelimeler = {
        "a", "s", "as", "aş", "t", "tas", "taş", "ve", "tic", "ticaret",
        "san", "sanayi", "ltd", "sti", "şti", "anonim", "sirketi", "şirketi",
        "turk", "türk", "holding", "yatirim", "yatırım", "ortakligi", "ortaklığı",
    }
    kelimeler = []
    for k in temiz.split():
        if tr_kucult(k) in durak_kelimeler or len(k) < 2:
            continue
        kelimeler.append(k)
        if len(kelimeler) >= 2:
            break
    kisa = " ".join(kelimeler).strip()
    if len(kisa) < 4 or tr_kucult(kisa) == tr_kucult(sembol):
        return ""
    return kisa


def hisse_tipi_belirle(sembol, aciklama, sektor, endustri):
    birlesik = tr_kucult(f"{aciklama} {sektor} {endustri}")
    if sembol.endswith(("GYO", "GY")) or any(
        k in birlesik for k in ["gyo", "gayrimenkul", "real estate", "reit"]
    ):
        return "GYO"
    if any(
        k in birlesik
        for k in ["finance", "finans", "bank", "sigorta", "insurance", "leasing", "faktoring", "aracı kurum", "araci kurum", "tasarruf"]
    ):
        return "FINANS"
    return "STANDART"


def hafiza_yukle():
    varsayilan = {
        "gunluk_sinyaller": {},
        "haftalik_kayitlar": [],
        "portfoy_zirveler": {},
        "portfoy_alarmlar": {},
        "portfoy_gorulen_haberler": {},
        "izleme_alarmlar": {},
        "izleme_gorulen_haberler": {},
        "gun_sonu_gonderildi": "",
        "haftalik_karne_gonderildi": "",
    }
    if not os.path.exists(HAFIZA_DOSYASI):
        return varsayilan
    try:
        with open(HAFIZA_DOSYASI, "r", encoding="utf-8") as f:
            veri = json.load(f)
        if not isinstance(veri, dict):
            return varsayilan
        for k, v in varsayilan.items():
            veri.setdefault(k, v)
        return veri
    except Exception as e:
        print(f"[Hafiza] Okuma hatasi, sifirdan baslatiliyor: {e}")
        return varsayilan


def hafiza_kaydet(hafiza):
    sinir_tarih = (simdi_tsi() - timedelta(days=14)).strftime("%Y-%m-%d")
    hafiza["gunluk_sinyaller"] = {
        t: v for t, v in hafiza["gunluk_sinyaller"].items() if t >= sinir_tarih
    }
    hafiza["portfoy_alarmlar"] = {
        t: v for t, v in hafiza["portfoy_alarmlar"].items() if t >= sinir_tarih
    }
    hafiza["izleme_alarmlar"] = {
        t: v for t, v in hafiza["izleme_alarmlar"].items() if t >= sinir_tarih
    }
    hafiza["portfoy_gorulen_haberler"] = {
        k: t for k, t in hafiza["portfoy_gorulen_haberler"].items() if t >= sinir_tarih
    }
    hafiza["izleme_gorulen_haberler"] = {
        k: t for k, t in hafiza["izleme_gorulen_haberler"].items() if t >= sinir_tarih
    }
    hafiza["haftalik_kayitlar"] = [
        k for k in hafiza["haftalik_kayitlar"] if k.get("tarih", "") >= sinir_tarih
    ]
    with open(HAFIZA_DOSYASI, "w", encoding="utf-8") as f:
        json.dump(hafiza, f, ensure_ascii=False, indent=2)


def sogumadaki_semboller(hafiza, gun_sayisi):
    sinir = (simdi_tsi() - timedelta(days=gun_sayisi)).strftime("%Y-%m-%d")
    sonuc = set()
    for tarih, kayitlar in hafiza.get("gunluk_sinyaller", {}).items():
        if tarih >= sinir and isinstance(kayitlar, dict):
            sonuc.update(kayitlar.keys())
    return sonuc


def telegram_gonder(mesaj):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("[Telegram] HATA: TELEGRAM_TOKEN veya TELEGRAM_CHAT_ID bos!")
        print(mesaj)
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    parcalar = [mesaj[i : i + 3900] for i in range(0, len(mesaj), 3900)]
    basarili = True
    for parca in parcalar:
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": parca,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            r = requests.post(url, json=payload, timeout=15)
            if r.status_code != 200:
                print(f"[Telegram] API Hatasi ({r.status_code}): {r.text}")
                basarili = False
            else:
                print("[Telegram] Mesaj basariyla iletildi.")
            time.sleep(0.4)
        except Exception as e:
            print(f"[Telegram] Istek hatasi: {e}")
            basarili = False
    return basarili


# =============================================================================
# 3. TRADINGVIEW VERI CEKME VE PIYASA REJIMI
# =============================================================================
def xu100_cek():
    cols = ["close", "change", "EMA20", "EMA50", "RSI", "Perf.W", "Perf.1M"]
    payload = {
        "symbols": {"tickers": ["BIST:XU100"]},
        "columns": cols,
    }
    try:
        r = requests.post(TV_SCAN_URL, json=payload, timeout=15)
        r.raise_for_status()
        data = r.json().get("data", [])
        if data:
            return dict(zip(cols, data[0]["d"]))
    except Exception as e:
        print(f"[XU100] Veri hatasi: {e}")
    return {}


def piyasa_rejimi_hesapla(xu100):
    fiyat = sayi(xu100.get("close"))
    ema20 = sayi(xu100.get("EMA20"))
    ema50 = sayi(xu100.get("EMA50"))
    degisim = sayi(xu100.get("change"))

    if fiyat <= 0 or ema20 <= 0 or ema50 <= 0:
        return "BELIRSIZ", 62, "XU100 verisi alinamadi (Varsayilan esik: 62)"

    if fiyat > ema20 and ema20 > ema50:
        rejim, esik, ikon = "GÜÇLÜ BOĞA", 58, "🟢"
    elif fiyat < ema20 and fiyat < ema50:
        rejim, esik, ikon = "ZAYIF / AYI", 70, "🔴"
    else:
        rejim, esik, ikon = "SEÇİCİ / YATAY", 64, "🟡"

    ozet = (
        f"{ikon} <b>Piyasa Rejimi:</b> {rejim} | XU100: <code>{fiyat:,.0f}</code> "
        f"({degisim:+.2f}%) | Eşik: <b>{esik}</b>"
    )
    return rejim, esik, ozet


def bist_hisselerini_cek():
    payload = {
        "filter": [
            {"left": "type", "operation": "in_range", "right": ["stock"]},
            {"left": "close", "operation": "greater", "right": 0},
        ],
        "options": {"lang": "tr"},
        "symbols": {"query": {"types": []}, "tickers": []},
        "columns": TV_COLUMNS,
        "sort": {"sortBy": "volume", "sortOrder": "desc"},
        "range": [0, 650],
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://tr.tradingview.com/",
        "Accept": "application/json",
    }

    son_hata = None
    for deneme in range(1, 4):
        try:
            with requests.Session() as s:
                r = s.post(TV_SCAN_URL, json=payload, headers=headers, timeout=30)
                r.raise_for_status()
                ham_liste = r.json().get("data", [])
            hisseler = []
            for satir in ham_liste:
                veri = dict(zip(TV_COLUMNS, satir["d"]))
                if veri.get("name"):
                    hisseler.append(veri)
            if hisseler:
                return hisseler
        except Exception as e:
            son_hata = e
            print(f"[TradingView] Deneme {deneme}/3 hatasi: {e}")
            time.sleep(2 * deneme)

    raise RuntimeError(f"TradingView verisi alinamadi: {son_hata}")



# =============================================================================
# 4. V2 CANLI HABER MOTORU (CIFT SORGU + SPK KALKANI + YALANLAMA + GEMINI)
# =============================================================================
def canli_haberleri_cek(sembol, aciklama="", limit=7, sadece_kritik=False):
    kisa_ad = sirket_kisa_adi_cikar(aciklama, sembol)
    kimlik = f'("{sembol}" OR "{kisa_ad}")' if kisa_ad else f'"{sembol}"'

    sorgular = [
        (
            f'{kimlik} (KAP OR SPK OR VBTS OR "işlem yasağı" OR "yapay piyasa" OR "brüt takas" '
            f'OR "tek fiyat" OR "yakın izleme" OR bedelli OR bedelsiz OR temettü OR ihale '
            f'OR "yeni iş" OR bilanço OR "pay geri alım" OR "pay satış") when:7d'
        ),
    ]
    if not sadece_kritik:
        sorgular.append(
            f'{kimlik} (hisse OR BIST OR borsa) '
            f'(Bloomberg OR Foreks OR Ekonomim OR Investing OR Matriks OR Dünya OR KAP) when:10d'
        )
        sorgular.append(f'"{sembol}" (hisse OR BIST OR borsa) when:14d')

    basliklar_goruldu = set()
    haberler = []
    headers = {"User-Agent": "Mozilla/5.0 (compatible; BISTTarayici/2.0)"}

    for sorgu in sorgular:
        if len(haberler) >= limit:
            break
        encoded = urllib.parse.quote_plus(sorgu)
        url = f"https://news.google.com/rss/search?q={encoded}&hl=tr&gl=TR&ceid=TR:tr"
        try:
            r = requests.get(url, headers=headers, timeout=10)
            if r.status_code != 200:
                continue
            kok = ET.fromstring(r.content)
            for item in kok.findall(".//item"):
                baslik = (item.findtext("title") or "").strip()
                norm_baslik = tr_kucult(baslik)
                if not baslik or norm_baslik in basliklar_goruldu:
                    continue

                kaynak = (item.findtext("source") or "Finans").strip()
                guvenilir = any(g in tr_kucult(kaynak) for g in GUVENILIR_KAYNAKLAR)
                pub_raw = item.findtext("pubDate") or ""
                try:
                    dt = parsedate_to_datetime(pub_raw)
                    tarih_str = dt.astimezone(TURKIYE_SAATI).strftime("%d.%m %H:%M")
                    ts = dt.timestamp()
                except Exception:
                    tarih_str = "Güncel"
                    ts = 0.0

                basliklar_goruldu.add(norm_baslik)
                haberler.append({
                    "baslik": baslik,
                    "kaynak": kaynak,
                    "guvenilir": guvenilir,
                    "tarih": tarih_str,
                    "ts": ts,
                })
        except Exception as e:
            print(f"[Haber RSS] {sembol} cekilemedi: {e}")

    # En yeni ve guvenilir kaynaklari one al
    haberler.sort(key=lambda x: (x["ts"], 1 if x["guvenilir"] else 0), reverse=True)
    return haberler[:limit]


def haber_kirmizi_bayrak_tara(haberler):
    uyarilar = []
    ceza = 0
    direkt_ele = False
    yalanlama_notlari = []

    for haber in haberler:
        metin = tr_kucult(haber["baslik"])
        yalanlama_var = any(y in metin for y in YALANLAMA_KELIMELERI)

        for kelimeler, etiket, puan_etkisi, sert_eleme in KIRMIZI_BAYRAK_KURALLARI:
            if any(k in metin for k in kelimeler):
                if yalanlama_var:
                    yalanlama_notlari.append(f"{etiket} (yalanlama/bitiş ifadesi var)")
                    continue
                if etiket not in uyarilar:
                    uyarilar.append(etiket)
                    ceza += puan_etkisi
                if sert_eleme:
                    direkt_ele = True

    return {
        "uyarilar": uyarilar,
        "ceza": max(-10, ceza),
        "direkt_ele": direkt_ele,
        "yalanlama_notlari": list(dict.fromkeys(yalanlama_notlari)),
    }


def gemini_katalizor_puanla(sembol, aciklama, sektor):
    haberler = canli_haberleri_cek(sembol, aciklama=aciklama, limit=7, sadece_kritik=False)
    bayrak = haber_kirmizi_bayrak_tara(haberler)

    # SPK islem yasagi, VBTS, yakin izleme veya konkordato varsa Gemini'ye bile girmeden ele
    if bayrak["direkt_ele"]:
        ozet = f"Doğrudan elendi: {', '.join(bayrak['uyarilar'])}"
        return -10, ozet, bayrak["uyarilar"], True

    if not haberler:
        return 0, "Son 14 günde öne çıkan yeni haber/KAP bulunamadı.", bayrak["uyarilar"], False

    haber_metni = "\n".join(
        f"- [{h['tarih']} | {h['kaynak']}] {h['baslik']}" for h in haberler
    )
    bayrak_durumu = ", ".join(bayrak["uyarilar"]) if bayrak["uyarilar"] else "Yok"
    yalanlama_durumu = ", ".join(bayrak["yalanlama_notlari"]) if bayrak["yalanlama_notlari"] else "Yok"

    if not GEMINI_API_KEY or genai is None:
        ilk = haberler[0]
        return bayrak["ceza"], f"[{ilk['kaynak']}] {ilk['baslik'][:120]}", bayrak["uyarilar"], False

    prompt = (
        f"Borsa Istanbul hissesi {sembol} ({aciklama}, Sektor: {sektor}) icin asagidaki "
        f"GERCEK, TARIHLI ve GUNCEL haber basliklarini analiz et.\n\n"
        f"OTOMATIK BAYRAK TESPITI: {bayrak_durumu}\n"
        f"YALANLAMA/BITIS KONTROLU: {yalanlama_durumu}\n\n"
        f"HABERLER:\n{haber_metni}\n\n"
        f"Kurallar:\n"
        f"1. Son 7 gunde somut yeni is/ihale, guclu bilanco, pay geri alimi, temettu veya kapasite yatirimi varsa +1 ile +10 arasi puan ver.\n"
        f"2. Bedelli, ortak satisi, zarar, SPK/VBTS riski veya olumsuz haber varsa -1 ile -10 arasi puan ver.\n"
        f"3. Haber eskiyse, siradan piyasa yorumuysa veya sadece soylenti yalanlandiysa 0 ver.\n"
        f"4. Sadece su JSON formatinda yanit ver, baska metin ekleme:\n"
        f'{{"puan": 0, "yorum": "En kritik haberi ve kaynagini iceren tek kisa Turkce cumle"}}'
    )

    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        resp = client.models.generate_content(model=GEMINI_MODEL, contents=prompt)
        metin = (resp.text or "").strip()
        bas = metin.find("{")
        son = metin.rfind("}")
        if bas != -1 and son != -1:
            veri = json.loads(metin[bas : son + 1])
            ai_puan = max(-10, min(10, int(veri.get("puan", 0))))
            if bayrak["ceza"] < 0:
                ai_puan = min(ai_puan, bayrak["ceza"])
            yorum = str(veri.get("yorum", "")).strip()[:180]
            return ai_puan, yorum, bayrak["uyarilar"], False
    except Exception as e:
        print(f"[Gemini] {sembol} haber analizi hatasi: {e}")

    ilk = haberler[0]
    return bayrak["ceza"], f"[{ilk['kaynak']}] {ilk['baslik'][:120]}", bayrak["uyarilar"], False


# =============================================================================
# 5. V2 100 PUANLIK SKOR MOTORU (35 TEKNIK+RS + 20 PARA AKISI + 35 TEMEL + 10 HABER)
# =============================================================================
def teknik_puanla(v, xu100):
    puan = 0
    etiketler = []

    fiyat = sayi(v.get("close"))
    ema20 = sayi(v.get("EMA20"))
    ema50 = sayi(v.get("EMA50"))
    ema200 = sayi(v.get("EMA200"))
    rsi = sayi(v.get("RSI"), 50.0)
    adx = sayi(v.get("ADX"))
    di_pos = sayi(v.get("ADX+DI"))
    di_neg = sayi(v.get("ADX-DI"))

    # A) EMA ve Minervini Trend Dizilimi (Max 14)
    if ema20 > 0 and ema50 > 0 and ema200 > 0:
        if fiyat > ema20 > ema50 > ema200:
            puan += 14
            etiketler.append("Minervini Dizilim")
        elif fiyat > ema20 > ema50:
            puan += 10
        elif fiyat > ema20:
            puan += 6
    elif ema20 > 0 and fiyat > ema20:
        puan += 7

    # B) Trend Gucu ADX + Yon (Max 7)
    if adx >= 20 and di_pos > di_neg:
        puan += 7
    elif adx >= 14 and di_pos > di_neg:
        puan += 4
    elif di_pos > di_neg:
        puan += 2

    # C) RSI Dengesi + EMA20 Uzama Kontrolu (Max 10)
    if 52 <= rsi <= 68:
        puan += 6
    elif 45 <= rsi < 52 or 68 < rsi <= 74:
        puan += 4
    elif rsi > 78:
        puan -= 4
        etiketler.append("RSI Şişkin")

    if ema20 > 0:
        uzama_orani = (fiyat - ema20) / ema20
        if 0.0 <= uzama_orani <= 0.09:
            puan += 4
        elif uzama_orani > 0.15:
            puan -= 5
            etiketler.append("EMA20'den Uzamış")

    # D) Endekse Gore Goreceli Guc - Relative Strength (Max +4, Min -3)
    hisse_w = v.get("Perf.W")
    hisse_m = v.get("Perf.1M")
    xu_w = xu100.get("Perf.W")
    xu_m = xu100.get("Perf.1M")
    rs_fark_w = (sayi(hisse_w) - sayi(xu_w)) if (hisse_w is not None and xu_w is not None) else None
    rs_fark_m = (sayi(hisse_m) - sayi(xu_m)) if (hisse_m is not None and xu_m is not None) else None

    if rs_fark_w is not None and rs_fark_m is not None:
        if rs_fark_w >= 2.0 and rs_fark_m >= 2.0:
            puan += 4
            etiketler.append("Endeks Lideri (RS+)")
        elif rs_fark_w >= 2.0 or rs_fark_m >= 3.0:
            puan += 2
        elif rs_fark_w <= -4.0 and rs_fark_m <= -5.0:
            puan -= 3
            etiketler.append("Endeksten Zayıf")

    return max(0, min(35, puan)), etiketler


def para_akisi_puanla(v, sabah_seansi):
    puan = 0
    etiketler = []

    high = sayi(v.get("high"))
    low = sayi(v.get("low"))
    close = sayi(v.get("close"))
    kapanis_gucu = (close - low) / (high - low) if (high - low) > 0 else 0.5

    # A) CMF (bos gelirse gun ici mum para akisi vekili ile hesaplar)
    cmf_ham = v.get("ChaikinMoneyFlow")
    if cmf_ham is not None:
        cmf_val = sayi(cmf_ham, 0.0)
    else:
        cmf_val = (((close - low) - (high - close)) / (high - low) * 0.25) if (high - low) > 0 else 0.0

    if cmf_val >= 0.15:
        puan += 8
        etiketler.append("Güçlü CMF")
    elif cmf_val >= 0.05:
        puan += 5
    elif cmf_val > 0.0:
        puan += 2
    elif cmf_val <= -0.05:
        puan -= 5
        etiketler.append("Para Çıkışı")

    # B) MFI
    mfi_ham = v.get("MoneyFlow")
    mfi_val = sayi(mfi_ham, 50.0)
    if mfi_ham is not None:
        if 55 <= mfi_val <= 78:
            puan += 5
        elif 45 <= mfi_val < 55:
            puan += 3
        elif mfi_val > 82:
            puan -= 3
            etiketler.append("MFI Aşırı Alım")

    # C) RVOL + Kapanis Gucu (saatlik bos gelirse gunluge otomatik duser)
    rvol_gun = sayi(v.get("relative_volume_10d_calc"))
    rvol_saat = sayi(v.get("relative_volume_10d_calc|60"))
    if sabah_seansi and rvol_saat > 0:
        aktif_rvol = rvol_saat
        rvol_tipi = "1S"
    else:
        aktif_rvol = rvol_gun
        rvol_tipi = "1G"

    dagitim_riski = False
    if aktif_rvol >= 2.0 and kapanis_gucu >= 0.65:
        puan += 7
        etiketler.append("Hacim Patlaması")
    elif aktif_rvol >= 1.5 and kapanis_gucu >= 0.55:
        puan += 5
    elif aktif_rvol >= 1.1 and kapanis_gucu >= 0.50:
        puan += 2
    elif aktif_rvol >= 2.0 and kapanis_gucu < 0.35:
        puan -= 6
        dagitim_riski = True
        etiketler.append("Dağıtım Riski")

    return {
        "puan": max(-10, min(20, puan)),
        "cmf": cmf_val,
        "mfi": mfi_val,
        "rvol": aktif_rvol,
        "rvol_tipi": rvol_tipi,
        "kapanis_gucu": kapanis_gucu,
        "dagitim_riski": dagitim_riski,
        "etiketler": etiketler,
    }


def temel_puanla(v, hisse_tipi):
    puan = 0
    uyarilar = []

    fk = v.get("price_earnings_ttm")
    fd_favok = v.get("enterprise_value_ebitda_ttm")
    pddd = v.get("price_book_ratio")
    roe = v.get("return_on_equity")
    faaliyet_marji = v.get("operating_margin_ttm")
    borc_ozkaynak = v.get("debt_to_equity")
    cari_oran = v.get("current_ratio")
    ciro_buyume = v.get("total_revenue_yoy_growth_ttm")

    if hisse_tipi == "GYO":
        # GYO'lar F/K ile degil gercek PD/DD + bilanço sagligi ile puanlanir
        if pddd is not None and pddd > 0:
            if pddd <= 0.65:
                puan += 14
            elif pddd <= 0.85:
                puan += 9
            elif pddd <= 1.00:
                puan += 4
            else:
                puan -= 8
                uyarilar.append(f"GYO Pahalı (PD/DD: {pddd:.2f})")

        if roe is not None and roe >= 20:
            puan += 6
        elif roe is not None and roe >= 10:
            puan += 3

        if faaliyet_marji is not None and faaliyet_marji >= 20:
            puan += 5
        elif faaliyet_marji is not None and faaliyet_marji >= 10:
            puan += 3

        if borc_ozkaynak is not None and borc_ozkaynak <= 1.0:
            puan += 5
        elif borc_ozkaynak is not None and borc_ozkaynak <= 1.8:
            puan += 2

        if cari_oran is not None and cari_oran >= 1.3:
            puan += 5
        elif cari_oran is not None and cari_oran >= 1.0:
            puan += 2

    elif hisse_tipi == "FINANS":
        # Banka, sigorta ve finans sirketleri icin adil olcek (F/K + PD/DD + ROE + Buyume)
        if fk is not None and 0 < fk <= 8:
            puan += 10
        elif fk is not None and 8 < fk <= 14:
            puan += 6
        elif fk is not None and 14 < fk <= 20:
            puan += 3

        if pddd is not None and 0 < pddd <= 1.3:
            puan += 10
        elif pddd is not None and 1.3 < pddd <= 2.2:
            puan += 6
        elif pddd is not None and 2.2 < pddd <= 3.0:
            puan += 3
        elif pddd is not None and pddd > 3.5:
            puan -= 4
            uyarilar.append(f"Yüksek Finans PD/DD ({pddd:.2f})")

        if roe is not None and roe >= 28:
            puan += 10
        elif roe is not None and roe >= 18:
            puan += 6
        elif roe is not None and roe >= 12:
            puan += 3

        if ciro_buyume is not None and ciro_buyume >= 35:
            puan += 5
        elif ciro_buyume is not None and ciro_buyume >= 18:
            puan += 3

    else:
        # Standart sanayi, teknoloji, hizmet, perakende sirketleri
        if fk is not None and 0 < fk <= 15:
            puan += 5
        elif fk is not None and 15 < fk <= 28:
            puan += 3

        if fd_favok is not None and 0 < fd_favok <= 10:
            puan += 5
        elif fd_favok is not None and 10 < fd_favok <= 16:
            puan += 3

        if roe is not None and roe >= 22:
            puan += 5
        elif roe is not None and roe >= 12:
            puan += 3

        if faaliyet_marji is not None and faaliyet_marji >= 12:
            puan += 5
        elif faaliyet_marji is not None and faaliyet_marji >= 6:
            puan += 3

        if borc_ozkaynak is not None and borc_ozkaynak <= 1.2:
            puan += 4
        elif borc_ozkaynak is not None and borc_ozkaynak <= 2.0:
            puan += 2

        if cari_oran is not None and cari_oran >= 1.4:
            puan += 4
        elif cari_oran is not None and cari_oran >= 1.0:
            puan += 2

        if ciro_buyume is not None and ciro_buyume >= 35:
            puan += 7
        elif ciro_buyume is not None and ciro_buyume >= 18:
            puan += 4

    halka_acik = sayi(v.get("float_shares_outstanding"))
    toplam_pay = sayi(v.get("total_shares_outstanding_fundamental"))
    if halka_acik > 0 and toplam_pay > 0:
        aciklik_orani = (halka_acik / toplam_pay) * 100
        if aciklik_orani >= 75:
            uyarilar.append(f"Yüksek Halka Açıklık (%{aciklik_orani:.0f})")

    return max(0, min(35, puan)), uyarilar


def risk_ve_hedef_hesapla(fiyat, atr):
    aktif_atr = atr if atr > 0 else fiyat * 0.03
    stop = max(0.01, fiyat - (2.0 * aktif_atr))
    risk = max(0.01, fiyat - stop)
    hedef_2r = fiyat + (2.0 * risk)
    hedef_3r = fiyat + (3.0 * risk)
    risk_yuzde = (risk / fiyat) * 100

    # Risk bazli pozisyon boyutlandirma (Max 300 TL stop zarari ve Max 3.000 TL islem tutari)
    risk_lot = int(ISLEM_BASI_MAX_RISK_TL // risk)
    butce_lot = int(ISLEM_BASI_MAX_BUTCE_TL // fiyat) if fiyat > 0 else 0
    onerilen_lot = max(1, min(risk_lot, butce_lot)) if butce_lot >= 1 else 0
    pozisyon_tutari = onerilen_lot * fiyat
    gercek_risk_tl = onerilen_lot * risk

    return {
        "stop": stop,
        "hedef_2r": hedef_2r,
        "hedef_3r": hedef_3r,
        "risk_yuzde": risk_yuzde,
        "onerilen_lot": onerilen_lot,
        "pozisyon_tutari": pozisyon_tutari,
        "gercek_risk_tl": gercek_risk_tl,
    }


def portfoy_sektor_haritasi_olustur(hisse_haritasi):
    sektor_map = {}
    for sembol in PORTFOY:
        v = hisse_haritasi.get(sembol)
        sektor = (v.get("sector") or "").strip() if v else ""
        if sektor:
            sektor_map.setdefault(sektor, []).append(sembol)
    return sektor_map


# =============================================================================
# 6. PORTFOY KORUMA KALKANI (FIYAT + OLUMSUZ & OLUMLU KAP ALARMLARI)
# =============================================================================
def haber_olay_kontrol_et(sembol, aciklama, tip_etiket, gorulen_haberler, bugun_alarmlar, bugun_str, mesaj_listesi):
    haberler = canli_haberleri_cek(sembol, aciklama=aciklama, limit=6, sadece_kritik=True)
    for haber in haberler:
        haber_anahtar = f"{sembol}|{tr_kucult(haber['baslik'][:120])}"
        if haber_anahtar in gorulen_haberler:
            continue

        metin = tr_kucult(haber["baslik"])
        yalanlama_var = any(y in metin for y in YALANLAMA_KELIMELERI)

        kirmizi_etiketler = [
            etiket
            for kelimeler, etiket, _, _ in KIRMIZI_BAYRAK_KURALLARI
            if any(k in metin for k in kelimeler)
        ]

        if kirmizi_etiketler and not yalanlama_var:
            gorulen_haberler[haber_anahtar] = bugun_str
            ana_etiket = kirmizi_etiketler[0]
            gunluk_anahtar = f"{sembol}_KIRMIZI_{ana_etiket}"
            if gunluk_anahtar not in bugun_alarmlar:
                mesaj_listesi.append(
                    f"📢 <b>KAP KIRMIZI BAYRAK ({sembol} | {tip_etiket})</b>\n"
                    f"Tür: <b>{html.escape(', '.join(kirmizi_etiketler))}</b>\n"
                    f"Başlık: <i>{html.escape(haber['baslik'])}</i>\n"
                    f"Kaynak: {html.escape(haber['kaynak'])} ({html.escape(haber['tarih'])})"
                )
                bugun_alarmlar.add(gunluk_anahtar)
            continue

        olumlu_etiketler = [
            etiket
            for kelimeler, etiket in OLUMLU_KAP_KURALLARI
            if any(k in metin for k in kelimeler)
        ]
        if olumlu_etiketler and not kirmizi_etiketler:
            gorulen_haberler[haber_anahtar] = bugun_str
            ana_etiket = olumlu_etiketler[0]
            gunluk_anahtar = f"{sembol}_OLUMLU_{ana_etiket}"
            if gunluk_anahtar not in bugun_alarmlar:
                mesaj_listesi.append(
                    f"🌟 <b>OLUMLU KAP / HABER ({sembol} | {tip_etiket})</b>\n"
                    f"Tür: <b>{html.escape(', '.join(olumlu_etiketler))}</b>\n"
                    f"Başlık: <i>{html.escape(haber['baslik'])}</i>\n"
                    f"Kaynak: {html.escape(haber['kaynak'])} ({html.escape(haber['tarih'])})"
                )
                bugun_alarmlar.add(gunluk_anahtar)


def portfoy_kontrol_et(hisse_haritasi, hafiza, bugun_str):
    bugun_alarmlar = set(hafiza["portfoy_alarmlar"].get(bugun_str, []))
    gorulen_haberler = hafiza.setdefault("portfoy_gorulen_haberler", {})
    yeni_mesajlar = []

    for sembol, bilgi in PORTFOY.items():
        tip = bilgi.get("tip", "trade").upper()
        veri = hisse_haritasi.get(sembol)
        aciklama = (veri.get("description") or "") if veri else ""

        if veri:
            fiyat = sayi(veri.get("close"))
            ema20 = sayi(veri.get("EMA20"))
            maliyet = bilgi["maliyet"]
            adet = bilgi["adet"]

            if fiyat > 0:
                kz_yuzde = ((fiyat - maliyet) / maliyet) * 100
                kz_tl = (fiyat - maliyet) * adet

                eski_zirve = sayi(hafiza["portfoy_zirveler"].get(sembol), maliyet)
                guncel_zirve = max(eski_zirve, fiyat)
                hafiza["portfoy_zirveler"][sembol] = round(guncel_zirve, 4)

                stop_anahtar = f"{sembol}_STOP"
                if kz_yuzde <= -STOP_LOSS_YUZDE and stop_anahtar not in bugun_alarmlar:
                    yeni_mesajlar.append(
                        f"🚨 <b>STOP-LOSS UYARISI ({sembol} | {tip})</b>\n"
                        f"Fiyat: <code>{fiyat:.2f} TL</code> | Maliyet: <code>{maliyet:.2f} TL</code>\n"
                        f"Durum: <b>{kz_yuzde:+.2f}%</b> ({kz_tl:+,.0f} TL) — -%{STOP_LOSS_YUZDE:.0f} sınırı aşıldı."
                    )
                    bugun_alarmlar.add(stop_anahtar)

                zirve_kar = ((guncel_zirve - maliyet) / maliyet) * 100
                zirveden_dusus = ((guncel_zirve - fiyat) / guncel_zirve) * 100 if guncel_zirve > 0 else 0
                iz_anahtar = f"{sembol}_TRAILING"
                if zirve_kar >= 10.0 and zirveden_dusus >= IZ_SUREN_STOP_YUZDE and iz_anahtar not in bugun_alarmlar:
                    yeni_mesajlar.append(
                        f"🛡️ <b>İZ SÜREN STOP UYARISI ({sembol} | {tip})</b>\n"
                        f"Zirve: <code>{guncel_zirve:.2f} TL</code> → Güncel: <code>{fiyat:.2f} TL</code> (-%{zirveden_dusus:.1f})\n"
                        f"Mevcut K/Z: <b>{kz_yuzde:+.2f}%</b> ({kz_tl:+,.0f} TL) — Kâr koruma değerlendir."
                    )
                    bugun_alarmlar.add(iz_anahtar)

                ema_anahtar = f"{sembol}_EMA20"
                if ema20 > 0 and fiyat < ema20 and ema_anahtar not in bugun_alarmlar:
                    yeni_mesajlar.append(
                        f"⚠️ <b>EMA20 ALTI SEYİR ({sembol} | {tip})</b>\n"
                        f"Fiyat: <code>{fiyat:.2f} TL</code> | EMA20: <code>{ema20:.2f} TL</code> | K/Z: <b>{kz_yuzde:+.2f}%</b>"
                    )
                    bugun_alarmlar.add(ema_anahtar)

        haber_olay_kontrol_et(
            sembol, aciklama, tip, gorulen_haberler, bugun_alarmlar, bugun_str, yeni_mesajlar
        )

    hafiza["portfoy_alarmlar"][bugun_str] = list(bugun_alarmlar)
    if yeni_mesajlar:
        telegram_gonder("📌 <b>PORTFÖY KORUMA VE KAP ALARMI</b>\n\n" + "\n\n".join(yeni_mesajlar))
        print(f"[Portfoy] {len(yeni_mesajlar)} yeni uyari gonderildi.")
    else:
        print(f"[Portfoy] Yeni alarm yok (Bugun daha once gonderilen: {len(bugun_alarmlar)}).")


def izleme_listesi_kontrol_et(hisse_haritasi, hafiza, bugun_str, sabah_seansi):
    if not IZLEME_LISTESI:
        return

    bugun_alarmlar = set(hafiza["izleme_alarmlar"].get(bugun_str, []))
    gorulen_haberler = hafiza.setdefault("izleme_gorulen_haberler", {})
    yeni_mesajlar = []

    for sembol, kural in IZLEME_LISTESI.items():
        veri = hisse_haritasi.get(sembol)
        aciklama = (veri.get("description") or "") if veri else ""

        if veri:
            fiyat = sayi(veri.get("close"))
            degisim = sayi(veri.get("change"))
            rvol_gun = sayi(veri.get("relative_volume_10d_calc"))
            rvol_saat = sayi(veri.get("relative_volume_10d_calc|60"))
            aktif_rvol = rvol_saat if (sabah_seansi and rvol_saat > 0) else rvol_gun

            hedef = kural["hedef_kirilim"]
            min_rvol = kural.get("min_rvol", 1.2)
            kirilim_anahtar = f"{sembol}_KIRILIM"

            if fiyat >= hedef and aktif_rvol >= min_rvol and kirilim_anahtar not in bugun_alarmlar:
                yeni_mesajlar.append(
                    f"🎯 <b>KIRILIM ALARMI ({sembol})</b>\n"
                    f"Fiyat: <code>{fiyat:.2f} TL</code> ({degisim:+.2f}%) ≥ Hedef: <code>{hedef:.2f} TL</code>\n"
                    f"Hacim (RVOL): <code>{aktif_rvol:.2f}x</code> | Not: <i>{html.escape(kural.get('not', ''))}</i>"
                )
                bugun_alarmlar.add(kirilim_anahtar)

        haber_olay_kontrol_et(
            sembol, aciklama, "İZLEME", gorulen_haberler, bugun_alarmlar, bugun_str, yeni_mesajlar
        )

    hafiza["izleme_alarmlar"][bugun_str] = list(bugun_alarmlar)
    if yeni_mesajlar:
        telegram_gonder("👀 <b>ÖZEL İZLEME LİSTESİ ALARMI</b>\n\n" + "\n\n".join(yeni_mesajlar))
        print(f"[Izleme] {len(yeni_mesajlar)} yeni izleme alarmi gonderildi.")


# =============================================================================
# 7. GUN SONU OZETI VE AKILLI CUMA HAFTALIK KARNE (2R / STOP TAKIBI)
# =============================================================================
def haftalik_kayitlari_guncelle(hafiza, hisse_haritasi):
    son_7_gun = (simdi_tsi() - timedelta(days=7)).strftime("%Y-%m-%d")
    for k in hafiza.get("haftalik_kayitlar", []):
        if k.get("tarih", "") < son_7_gun:
            continue
        v = hisse_haritasi.get(k.get("sembol"))
        if not v:
            continue
        high = sayi(v.get("high"), sayi(v.get("close")))
        low = sayi(v.get("low"), sayi(v.get("close")))
        stop = sayi(k.get("stop"))
        hedef_2r = sayi(k.get("hedef_2r"))

        if hedef_2r > 0 and high >= hedef_2r and not k.get("stop_goruldu"):
            k["hedef_2r_goruldu"] = True
        if stop > 0 and low > 0 and low <= stop and not k.get("hedef_2r_goruldu"):
            k["stop_goruldu"] = True


def gun_sonu_ozeti_gonder(rejim_ozet, analiz_listesi, hisse_haritasi, bugun_str):
    en_iyiler = sorted(analiz_listesi, key=lambda x: x["on_puan"], reverse=True)[:5]

    para_liderleri = [
        x for x in analiz_listesi
        if not x["akis"]["dagitim_riski"] and x["akis"]["cmf"] >= 0.05 and x["akis"]["rvol"] >= 1.3
    ]
    para_liderleri = sorted(
        para_liderleri,
        key=lambda x: (x["akis"]["cmf"] * x["akis"]["rvol"]),
        reverse=True,
    )[:5]

    satirlar = [
        f"🌙 <b>BIST GÜN SONU KAPANIŞ ÖZETİ ({bugun_str})</b>",
        rejim_ozet,
        "",
        "🏆 <b>Günün En Yüksek Skorlu 5 Hissesi (Ön Skor / 90):</b>",
    ]
    for i, x in enumerate(en_iyiler, 1):
        satirlar.append(
            f"{i}. <b>{x['sembol']}</b> — <code>{x['fiyat']:.2f} TL</code> ({x['degisim']:+.2f}%) | "
            f"Skor: <b>{x['on_puan']}</b> | CMF: <code>{x['akis']['cmf']:.2f}</code>"
        )

    satirlar.append("")
    satirlar.append("💰 <b>Kurumsal Para Girişi Liderleri (CMF + RVOL):</b>")
    if para_liderleri:
        for i, x in enumerate(para_liderleri, 1):
            satirlar.append(
                f"{i}. <b>{x['sembol']}</b> — CMF <code>{x['akis']['cmf']:.2f}</code> | "
                f"MFI <code>{x['akis']['mfi']:.0f}</code> | RVOL <code>{x['akis']['rvol']:.2f}x</code> ({x['degisim']:+.2f}%)"
            )
    else:
        satirlar.append("• Bugün kriterleri geçen güçlü para girişi lideri oluşmadı.")

    satirlar.append("")
    satirlar.append("💼 <b>Portföy Kapanış Özeti:</b>")
    top_maliyet = 0.0
    top_deger = 0.0
    for sembol, bilgi in PORTFOY.items():
        v = hisse_haritasi.get(sembol)
        fiyat = sayi(v.get("close")) if v else bilgi["maliyet"]
        maliyet_tutar = bilgi["adet"] * bilgi["maliyet"]
        guncel_tutar = bilgi["adet"] * fiyat
        kz_yuzde = ((fiyat - bilgi["maliyet"]) / bilgi["maliyet"]) * 100
        top_maliyet += maliyet_tutar
        top_deger += guncel_tutar
        satirlar.append(f"• <b>{sembol}</b>: <code>{fiyat:.2f} TL</code> ({kz_yuzde:+.2f}%)")

    net_kz = top_deger - top_maliyet
    net_yuzde = (net_kz / top_maliyet * 100) if top_maliyet > 0 else 0
    satirlar.append(
        f"\n📊 <b>Toplam Portföy:</b> <code>{top_deger:,.0f} TL</code> | "
        f"Net K/Z: <b>{net_kz:+,.0f} TL ({net_yuzde:+.2f}%)</b>"
    )

    telegram_gonder("\n".join(satirlar))


def haftalik_karne_gonder(hafiza, hisse_haritasi):
    son_5_gun = (simdi_tsi() - timedelta(days=5)).strftime("%Y-%m-%d")
    kayitlar = [k for k in hafiza["haftalik_kayitlar"] if k.get("tarih", "") >= son_5_gun]

    if not kayitlar:
        telegram_gonder("📋 <b>HAFTALIK DENETİM KARNESİ</b>\n\nBu hafta kriterleri geçen sinyal kaydedilmedi.")
        return

    sonuclar = []
    hedef_2r_list = []
    stop_list = []

    for k in kayitlar:
        sembol = k["sembol"]
        giris = sayi(k["fiyat"])
        guncel = sayi(hisse_haritasi.get(sembol, {}).get("close"))
        if k.get("hedef_2r_goruldu"):
            hedef_2r_list.append(sembol)
        if k.get("stop_goruldu"):
            stop_list.append(sembol)
        if giris > 0 and guncel > 0:
            getiri = ((guncel - giris) / giris) * 100
            sonuclar.append((sembol, k["tarih"], giris, guncel, getiri))

    if not sonuclar:
        return

    kazanan = sum(1 for x in sonuclar if x[4] > 0)
    basari_orani = (kazanan / len(sonuclar)) * 100
    ort_getiri = sum(x[4] for x in sonuclar) / len(sonuclar)
    en_iyi = max(sonuclar, key=lambda x: x[4])
    en_kotu = min(sonuclar, key=lambda x: x[4])

    hedef_str = f" ({', '.join(hedef_2r_list)})" if hedef_2r_list else ""
    stop_str = f" ({', '.join(stop_list)})" if stop_list else ""

    mesaj = (
        f"📋 <b>HAFTALIK SİNYAL DENETİM KARNESİ</b>\n\n"
        f"• Toplam Sinyal: <b>{len(sonuclar)}</b>\n"
        f"• Pozitif Kapanan: <b>{kazanan}</b> (Başarı: <b>%{basari_orani:.1f}</b>)\n"
        f"• Ortalama Getiri: <b>{ort_getiri:+.2f}%</b>\n"
        f"• 🎯 2R Hedefine Ulaşan: <b>{len(hedef_2r_list)}</b>{html.escape(hedef_str)}\n"
        f"• 🛑 Stop Kıran: <b>{len(stop_list)}</b>{html.escape(stop_str)}\n"
        f"• En İyi Sinyal: <b>{en_iyi[0]}</b> ({en_iyi[4]:+.2f}%)\n"
        f"• En Zayıf Sinyal: <b>{en_kotu[0]}</b> ({en_kotu[4]:+.2f}%)"
    )
    telegram_gonder(mesaj)


# =============================================================================
# 8. ANA CALISTIRMA AKISI
# =============================================================================
def ana_calistir():
    simdi = simdi_tsi()
    bugun_str = simdi.strftime("%Y-%m-%d")
    hafta_str = simdi.strftime("%Y-W%W")
    sabah_seansi = (simdi.hour < 14) or (simdi.hour == 14 and simdi.minute < 30)
    gun_sonu_penceresi = (simdi.hour == 18 and simdi.minute >= 10) or (simdi.hour == 19 and simdi.minute == 0)

    print(f"[Baslatildi - V2] {simdi.strftime('%Y-%m-%d %H:%M TSI')}")
    hafiza = hafiza_yukle()

    xu100 = xu100_cek()
    rejim, esik_puan, rejim_ozet = piyasa_rejimi_hesapla(xu100)

    ham_hisseler = bist_hisselerini_cek()
    hisse_haritasi = {h["name"]: h for h in ham_hisseler}
    portfoy_sektorleri = portfoy_sektor_haritasi_olustur(hisse_haritasi)

    # Haftalik sinyallerin 2R / Stop durumlarini canli guncelle
    haftalik_kayitlari_guncelle(hafiza, hisse_haritasi)

    # Veri kalitesi teshisi
    dolu_cmf = sum(1 for h in ham_hisseler if h.get("ChaikinMoneyFlow") is not None)
    dolu_mfi = sum(1 for h in ham_hisseler if h.get("MoneyFlow") is not None)
    dolu_rvol_1g = sum(1 for h in ham_hisseler if h.get("relative_volume_10d_calc") is not None)
    dolu_rvol_1s = sum(1 for h in ham_hisseler if h.get("relative_volume_10d_calc|60") is not None)
    print(
        f"[Teshis] Toplam BIST (stock): {len(ham_hisseler)} | "
        f"CMF dolu: {dolu_cmf} | MFI dolu: {dolu_mfi} | "
        f"RVOL(1G) dolu: {dolu_rvol_1g} | RVOL(1S) dolu: {dolu_rvol_1s}"
    )

    # 1) Portfoy koruma + olumlu/olumsuz KAP alarmlari
    portfoy_kontrol_et(hisse_haritasi, hafiza, bugun_str)

    # 2) Ozel izleme listesi (ATATP vb.) kirilim ve KAP alarmlari
    izleme_listesi_kontrol_et(hisse_haritasi, hafiza, bugun_str, sabah_seansi)

    # 3) Tum BIST hisselerini likidite, fiyat ve piyasa degeri filtresinden gecir
    analiz_listesi = []
    for v in ham_hisseler:
        sembol = v["name"]
        fiyat = sayi(v.get("close"))
        hacim_lot = sayi(v.get("volume"))
        hacim_tl = fiyat * hacim_lot
        piyasa_degeri = sayi(v.get("market_cap_basic"))

        aktif_hacim_esigi = (MIN_GUNLUK_HACIM_TL * 0.4) if sabah_seansi else MIN_GUNLUK_HACIM_TL
        if hacim_tl < aktif_hacim_esigi or piyasa_degeri < MIN_PIYASA_DEGERI_TL:
            continue
        if fiyat > MAX_HISSE_FIYATI_TL:
            continue

        aciklama = v.get("description") or sembol
        sektor = v.get("sector") or "Bilinmiyor"
        endustri = v.get("industry") or ""
        hisse_tipi = hisse_tipi_belirle(sembol, aciklama, sektor, endustri)

        tek_puan, tek_etiket = teknik_puanla(v, xu100)
        akis = para_akisi_puanla(v, sabah_seansi)
        tem_puan, tem_uyari = temel_puanla(v, hisse_tipi)

        if not sabah_seansi and hacim_tl < SIG_HACIM_UYARI_ESIGI:
            tem_uyari.append(f"Sığ Hacim ({hacim_tl / 1_000_000:.1f}M TL)")

        on_puan = tek_puan + akis["puan"] + tem_puan  # Max 90

        analiz_listesi.append({
            "sembol": sembol,
            "aciklama": aciklama,
            "sektor": sektor,
            "hisse_tipi": hisse_tipi,
            "fiyat": fiyat,
            "degisim": sayi(v.get("change")),
            "atr": sayi(v.get("ATR")),
            "tek_puan": tek_puan,
            "tem_puan": tem_puan,
            "akis": akis,
            "on_puan": on_puan,
            "etiketler": tek_etiket + akis["etiketler"],
            "uyarilar": tem_uyari,
            "ham": v,
        })

    en_yuksek_5 = sorted(analiz_listesi, key=lambda x: x["on_puan"], reverse=True)[:5]
    print(f"[Teshis] Filtreyi gecen: {len(analiz_listesi)} | Rejim: {rejim} | Esik: {esik_puan}")
    for x in en_yuksek_5:
        print(
            f"  -> {x['sembol']} ({x['hisse_tipi']}): OnSkor={x['on_puan']} "
            f"(Tek={x['tek_puan']}, Akis={x['akis']['puan']}, Tem={x['tem_puan']}) | "
            f"Deg={x['degisim']:+.2f}% | CMF={x['akis']['cmf']:.2f} | "
            f"RVOL({x['akis']['rvol_tipi']})={x['akis']['rvol']:.2f}x"
        )

    # 4) Gun Sonu Ozeti & Cuma Haftalik Karne (18:10-19:00 TSI arasi gunde 1 kez)
    if gun_sonu_penceresi:
        if hafiza.get("gun_sonu_gonderildi") != bugun_str:
            gun_sonu_ozeti_gonder(rejim_ozet, analiz_listesi, hisse_haritasi, bugun_str)
            hafiza["gun_sonu_gonderildi"] = bugun_str

        if simdi.weekday() == 4 and hafiza.get("haftalik_karne_gonderildi") != hafta_str:
            haftalik_karne_gonder(hafiza, hisse_haritasi)
            hafiza["haftalik_karne_gonderildi"] = hafta_str

        hafiza_kaydet(hafiza)
        print("[Tamamlandi] Gun sonu akisi bitti.")
        return

    # 5) Seans Ici Sinyal Secimi (5 gun soguma + tavan/dusuk prim korumasi)
    bugun_gonderilenler = hafiza["gunluk_sinyaller"].setdefault(bugun_str, {})
    soguma_seti = sogumadaki_semboller(hafiza, SINYAL_SOGUMA_GUN)

    adaylar = [
        x for x in analiz_listesi
        if x["sembol"] not in soguma_seti
        and x["sembol"] not in PORTFOY
        and not x["akis"]["dagitim_riski"]
        and x["akis"]["cmf"] > -0.02
        and MIN_GUNLUK_DEGISIM_YUZDE <= x["degisim"] <= MAX_GUNLUK_PRIM_YUZDE
        and x["on_puan"] >= (esik_puan - 8)
    ]
    adaylar.sort(key=lambda x: x["on_puan"], reverse=True)
    print(f"[Teshis] Gemini on elemesine giren aday sayisi: {len(adaylar)}")

    gonderilen_sayisi = 0
    for aday in adaylar[: MAX_SEANS_ICI_SINYAL * 3]:
        if gonderilen_sayisi >= MAX_SEANS_ICI_SINYAL:
            break

        haber_puan, haber_yorum, haber_uyarilari, direkt_ele = gemini_katalizor_puanla(
            aday["sembol"], aday["aciklama"], aday["sektor"]
        )
        if direkt_ele:
            print(f"  [Elendi - Kirmizi Bayrak] {aday['sembol']}: {haber_yorum}")
            continue

        toplam_puan = max(0, min(100, aday["on_puan"] + haber_puan))
        print(
            f"  [Aday] {aday['sembol']}: OnSkor={aday['on_puan']} + Haber={haber_puan:+d} "
            f"=> Toplam={toplam_puan} (Esik={esik_puan})"
        )

        if toplam_puan < esik_puan:
            continue

        tum_uyarilar = list(dict.fromkeys(aday["uyarilar"] + haber_uyarilari))
        risk = risk_ve_hedef_hesapla(aday["fiyat"], aday["atr"])
        akis = aday["akis"]

        # Sektor cakisma kontrolu
        ayni_sektor_hisseler = portfoy_sektorleri.get(aday["sektor"], [])
        if ayni_sektor_hisseler:
            sektor_notu = f"⚠️ <b>Sektör Çakışması:</b> Portföyde zaten {', '.join(ayni_sektor_hisseler)} var"
        else:
            sektor_notu = "✨ <b>Portföy Uyumu:</b> Yeni sektör (çeşitlilik katkısı)"

        etiket_str = ", ".join(aday["etiketler"]) if aday["etiketler"] else "Standart Trend"
        uyari_satiri = f"\n⚠️ <b>Risk Notu:</b> {html.escape(', '.join(tum_uyarilar))}" if tum_uyarilar else ""
        yorum_satiri = f"\n📰 <b>Haber / AI ({haber_puan:+d}):</b> {html.escape(haber_yorum)}" if haber_yorum else ""
        lot_satiri = (
            f"\n📐 <b>Önerilen Boyut:</b> <code>{risk['onerilen_lot']} lot</code> "
            f"(~<code>{risk['pozisyon_tutari']:,.0f} TL</code> | Stop riski: ~<code>{risk['gercek_risk_tl']:.0f} TL</code>)"
            if risk["onerilen_lot"] > 0
            else ""
        )

        mesaj = (
            f"🚀 <b>BIST SİNYAL: {html.escape(aday['sembol'])}</b> ({html.escape(aday['sektor'])})\n"
            f"<i>{html.escape(aday['aciklama'])}</i>\n\n"
            f"💵 <b>Fiyat:</b> <code>{aday['fiyat']:.2f} TL</code> ({aday['degisim']:+.2f}%)\n"
            f"⭐ <b>Toplam Puan:</b> <b>{toplam_puan}/100</b> "
            f"(Tek+RS: {aday['tek_puan']}/35 | Akış: {akis['puan']}/20 | Tem: {aday['tem_puan']}/35)\n"
            f"💰 <b>Para Akışı:</b> CMF <code>{akis['cmf']:.2f}</code> | "
            f"MFI <code>{akis['mfi']:.0f}</code> | RVOL({akis['rvol_tipi']}) <code>{akis['rvol']:.2f}x</code>\n"
            f"🏷️ <b>Öne Çıkan:</b> {html.escape(etiket_str)}\n"
            f"{sektor_notu}\n\n"
            f"🛑 <b>Stop (ATR):</b> <code>{risk['stop']:.2f} TL</code> (-%{risk['risk_yuzde']:.1f})\n"
            f"🎯 <b>1. Hedef (2R):</b> <code>{risk['hedef_2r']:.2f} TL</code> <i>(%50 kâr al + stopu maliyete çek)</i>\n"
            f"🎯 <b>2. Hedef (3R):</b> <code>{risk['hedef_3r']:.2f} TL</code>"
            f"{lot_satiri}"
            f"{uyari_satiri}"
            f"{yorum_satiri}"
        )

        if telegram_gonder(mesaj):
            bugun_gonderilenler[aday["sembol"]] = {
                "fiyat": aday["fiyat"],
                "puan": toplam_puan,
                "stop": round(risk["stop"], 2),
                "hedef_2r": round(risk["hedef_2r"], 2),
            }
            hafiza["haftalik_kayitlar"].append({
                "tarih": bugun_str,
                "sembol": aday["sembol"],
                "fiyat": aday["fiyat"],
                "puan": toplam_puan,
                "stop": round(risk["stop"], 2),
                "hedef_2r": round(risk["hedef_2r"], 2),
                "hedef_2r_goruldu": False,
                "stop_goruldu": False,
            })
            gonderilen_sayisi += 1

    hafiza_kaydet(hafiza)
    print(f"[Tamamlandi - V2] Rejim: {rejim} | Esik: {esik_puan} | Gonderilen yeni sinyal: {gonderilen_sayisi}")


if __name__ == "__main__":
    ana_calistir()
