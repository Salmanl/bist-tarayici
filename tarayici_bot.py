import html
import json
import os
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
# 1. AYARLAR VE PORTFOY TANIMLARI
# =============================================================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = "gemini-3.5-flash-lite"

HAFIZA_DOSYASI = "gonderilenler.json"
TURKIYE_SAATI = timezone(timedelta(hours=3))

# Tarama filtreleri
MIN_GUNLUK_HACIM_TL = 5_000_000        # 5 Milyon TL
MIN_PIYASA_DEGERI_TL = 500_000_000     # 500 Milyon TL
SIG_HACIM_UYARI_ESIGI = 25_000_000     # Elenmez, sadece Telegram'da uyari notu duser
MAX_SEANS_ICI_SINYAL = 5               # Tek calistirmada en fazla kac yeni sinyal gitsin
STOP_LOSS_YUZDE = 6.0                  # Portfoy sabit zarar kes (%)
IZ_SUREN_STOP_YUZDE = 7.0              # +%10 kar sonrasi zirveden dusus uyarisi (%)

# Mevcut portfoyun (cekirdek = uzun vade, trade = kisa vadeli kuralli islem)
PORTFOY = {
    "CELHA": {"adet": 18,  "maliyet": 31.968,  "tip": "trade"},
    "ENJSA": {"adet": 37,  "maliyet": 100.900, "tip": "cekirdek"},
    "KTLEV": {"adet": 300, "maliyet": 14.320,  "tip": "trade"},
    "MPARK": {"adet": 11,  "maliyet": 446.000, "tip": "cekirdek"},
    "PCILT": {"adet": 200, "maliyet": 27.322,  "tip": "cekirdek"},
    "PGSUS": {"adet": 10,  "maliyet": 153.400, "tip": "cekirdek"},
    "THYAO": {"adet": 9,   "maliyet": 322.750, "tip": "cekirdek"},
}

KIRMIZI_BAYRAK_KURALLARI = [
    (["vbts", "brüt takas", "tek fiyat", "emir paketi", "kredili işlem yasağı"], "VBTS / Tedbir Haberi", -8),
    (["bedelli sermaye", "bedelli artırım"], "Bedelli Sermaye Artırımı", -6),
    (["pay satış", "hisse satışı", "ortak satışı", "işlem gören tipe dönüşüm"], "Ortak/Pay Satış Baskısı", -5),
    (["zarar açıkladı", "net zarar"], "Zarar Bilançosu Haberi", -4),
]

TV_SCAN_URL = "https://scanner.tradingview.com/turkey/scan"
TV_COLUMNS = [
    "name",
    "description",
    "sector",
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
    "ChaikinMoneyFlow",
    "MoneyFlow",
    "relative_volume_10d_calc",
    "relative_volume_10d_calc|60",
    "price_earnings_ttm",
    "enterprise_value_ebitda_ttm",
    "return_on_equity",
    "operating_margin_ttm",
    "debt_to_equity",
    "current_ratio",
    "total_revenue_yoy_growth_ttm",
    "float_shares_outstanding",
    "total_shares_outstanding_fundamental",
]


# =============================================================================
# 2. YARDIMCI FONKSIYONLAR (ZAMAN, HAFIZA, TELEGRAM)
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


def hafiza_yukle():
    varsayilan = {
        "gunluk_sinyaller": {},
        "haftalik_kayitlar": [],
        "portfoy_zirveler": {},
        "portfoy_alarmlar": {},
        "portfoy_gorulen_haberler": {},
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


def hafiza_kaydet(hafiza, bugun_str):
    sinir_tarih = (simdi_tsi() - timedelta(days=14)).strftime("%Y-%m-%d")
    hafiza["gunluk_sinyaller"] = {
        t: v for t, v in hafiza["gunluk_sinyaller"].items() if t >= sinir_tarih
    }
    hafiza["portfoy_alarmlar"] = {
        t: v for t, v in hafiza["portfoy_alarmlar"].items() if t >= sinir_tarih
    }
    hafiza["portfoy_gorulen_haberler"] = {
        k: t for k, t in hafiza["portfoy_gorulen_haberler"].items() if t >= sinir_tarih
    }
    hafiza["haftalik_kayitlar"] = [
        k for k in hafiza["haftalik_kayitlar"] if k.get("tarih", "") >= sinir_tarih
    ]
    with open(HAFIZA_DOSYASI, "w", encoding="utf-8") as f:
        json.dump(hafiza, f, ensure_ascii=False, indent=2)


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
    cols = ["close", "change", "EMA20", "EMA50", "RSI"]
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

    ozet = f"{ikon} <b>Piyasa Rejimi:</b> {rejim} | XU100: <code>{fiyat:,.0f}</code> ({degisim:+.2f}%) | Eşik: <b>{esik}</b>"
    return rejim, esik, ozet


def bist_hisselerini_cek():
    payload = {
        "filter": [
            {"left": "type", "operation": "in_range", "right": ["stock", "dr"]},
            {"left": "close", "operation": "greater", "right": 0},
        ],
        "options": {"lang": "tr"},
        "symbols": {"query": {"types": []}, "tickers": []},
        "columns": TV_COLUMNS,
        "sort": {"sortBy": "volume", "sortOrder": "desc"},
        "range": [0, 800],
    }
    r = requests.post(TV_SCAN_URL, json=payload, timeout=25)
    r.raise_for_status()
    ham_liste = r.json().get("data", [])
    hisseler = []
    for satir in ham_liste:
        veri = dict(zip(TV_COLUMNS, satir["d"]))
        if veri.get("name"):
            hisseler.append(veri)
    return hisseler


# =============================================================================
# 4. CANLI HABER MOTORU (GOOGLE NEWS RSS + KIRMIZI BAYRAK + GEMINI)
# =============================================================================
def canli_haberleri_cek(sembol, limit=6, sadece_kritik=False):
    sorgular = [
        f'"{sembol}" (KAP OR VBTS OR "brüt takas" OR "tek fiyat" OR bedelli OR temettü OR ihale OR bilanço OR "pay alım" OR "pay satış") when:7d',
    ]
    if not sadece_kritik:
        sorgular.append(f'"{sembol}" (hisse OR BIST OR borsa) when:14d')

    basliklar_goruldu = set()
    haberler = []
    headers = {"User-Agent": "Mozilla/5.0 (compatible; BISTTarayici/1.0)"}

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
                if not baslik or baslik in basliklar_goruldu:
                    continue

                kaynak = (item.findtext("source") or "Finans").strip()
                pub_raw = item.findtext("pubDate") or ""
                try:
                    dt = parsedate_to_datetime(pub_raw)
                    tarih_str = dt.astimezone(TURKIYE_SAATI).strftime("%d.%m %H:%M")
                    ts = dt.timestamp()
                except Exception:
                    tarih_str = "Güncel"
                    ts = 0.0

                basliklar_goruldu.add(baslik)
                haberler.append({
                    "baslik": baslik,
                    "kaynak": kaynak,
                    "tarih": tarih_str,
                    "ts": ts,
                })
        except Exception as e:
            print(f"[Haber RSS] {sembol} cekilemedi: {e}")

    haberler.sort(key=lambda x: x["ts"], reverse=True)
    return haberler[:limit]


def haber_kirmizi_bayrak_tara(haberler):
    uyarilar = []
    ceza = 0
    tum_metin = " ".join(h["baslik"].lower() for h in haberler)

    for kelimeler, etiket, puan_etkisi in KIRMIZI_BAYRAK_KURALLARI:
        if any(k in tum_metin for k in kelimeler):
            uyarilar.append(etiket)
            ceza += puan_etkisi

    return uyarilar, max(-10, ceza)


def gemini_katalizor_puanla(sembol, aciklama, sektor, v):
    haberler = canli_haberleri_cek(sembol, limit=6, sadece_kritik=False)
    bayrak_uyarilar, bayrak_ceza = haber_kirmizi_bayrak_tara(haberler)

    if not haberler:
        return 0, "Son 14 günde öne çıkan yeni haber/KAP bulunamadı.", bayrak_uyarilar

    haber_metni = "\n".join(
        f"- [{h['tarih']} | {h['kaynak']}] {h['baslik']}" for h in haberler
    )

    if not GEMINI_API_KEY or genai is None:
        return bayrak_ceza, f"Son haber: {haberler[0]['baslik'][:120]}", bayrak_uyarilar

    prompt = (
        f"Borsa Istanbul hissesi {sembol} ({aciklama}, Sektor: {sektor}) icin asagidaki "
        f"GERCEK ve GUNCEL haber basliklarini analiz et.\n\n"
        f"HABERLER:\n{haber_metni}\n\n"
        f"Kural: Yeni ihale, guclu bilanco, pay geri alim, temettu, yatirim/kapasite artisi gibi "
        f"somut olumlu katalizor varsa pozitif puan (+1 ile +10); VBTS tedbiri, bedelli, ortak satisi, "
        f"zayif bilanco veya spekulatif uyari varsa negatif puan (-1 ile -10); siradan/notr haberlerde 0 ver.\n"
        f"Sadece su JSON formatinda yanit ver, baska metin ekleme:\n"
        f'{{"puan": 0, "yorum": "Haberlere dayali tek kisa Turkce ozet cumle"}}'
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
            if bayrak_ceza < 0:
                ai_puan = min(ai_puan, bayrak_ceza)
            yorum = str(veri.get("yorum", "")).strip()[:170]
            return ai_puan, yorum, bayrak_uyarilar
    except Exception as e:
        print(f"[Gemini] {sembol} haber analizi hatasi: {e}")

    return bayrak_ceza, f"Son haber: {haberler[0]['baslik'][:120]}", bayrak_uyarilar


# =============================================================================
# 5. 100 PUANLIK SKOR MOTORU (35 TEKNIK + 20 PARA AKISI + 35 TEMEL + 10 HABER)
# =============================================================================
def teknik_puanla(v):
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

    # A) EMA ve Minervini Trend Dizilimi (Max 15)
    if ema20 > 0 and ema50 > 0 and ema200 > 0:
        if fiyat > ema20 > ema50 > ema200:
            puan += 15
            etiketler.append("Minervini Dizilim")
        elif fiyat > ema20 > ema50:
            puan += 11
        elif fiyat > ema20:
            puan += 6
    elif ema20 > 0 and fiyat > ema20:
        puan += 7

    # B) Trend Gucu ADX + Yon (Max 8)
    if adx >= 20 and di_pos > di_neg:
        puan += 8
    elif adx >= 14 and di_pos > di_neg:
        puan += 5
    elif di_pos > di_neg:
        puan += 2

    # C) RSI Dengesi + Asiri Uzama Kontrolu (Max 12)
    if 52 <= rsi <= 68:
        puan += 8
    elif 45 <= rsi < 52 or 68 < rsi <= 74:
        puan += 5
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

    return max(0, min(35, puan)), etiketler


def para_akisi_puanla(v, sabah_seansi):
    puan = 0
    etiketler = []

    high = sayi(v.get("high"))
    low = sayi(v.get("low"))
    close = sayi(v.get("close"))
    kapanis_gucu = (close - low) / (high - low) if (high - low) > 0 else 0.5

    # A) CMF - Bos gelirse gun ici mum para akisi vekili ile hesapla (Max 8, Min -5)
    cmf_ham = v.get("ChaikinMoneyFlow")
    if cmf_ham is not None:
        cmf_val = sayi(cmf_ham, 0.0)
    else:
        # Gun ici Chaikin carpani (-0.25 ile +0.25 olceginde yedek hesap)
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

    # B) MFI - Hacim Agirlikli Momentum (Max 5, Min -3)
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

    # C) RVOL + Kapanis Gucu (Saatlik bos gelirse gunluge otomatik duser) (Max 7, Min -6)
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


def temel_puanla(v):
    puan = 0
    uyarilar = []

    fk = v.get("price_earnings_ttm")
    fd_favok = v.get("enterprise_value_ebitda_ttm")
    roe = v.get("return_on_equity")
    faaliyet_marji = v.get("operating_margin_ttm")
    borc_ozkaynak = v.get("debt_to_equity")
    cari_oran = v.get("current_ratio")
    ciro_buyume = v.get("total_revenue_yoy_growth_ttm")

    # A) Degerleme (Max 10)
    if fk is not None and 0 < fk <= 15:
        puan += 5
    elif fk is not None and 15 < fk <= 28:
        puan += 3

    if fd_favok is not None and 0 < fd_favok <= 10:
        puan += 5
    elif fd_favok is not None and 10 < fd_favok <= 16:
        puan += 3

    # B) Karlilik (Max 10)
    if roe is not None and roe >= 22:
        puan += 5
    elif roe is not None and roe >= 12:
        puan += 3

    if faaliyet_marji is not None and faaliyet_marji >= 12:
        puan += 5
    elif faaliyet_marji is not None and faaliyet_marji >= 6:
        puan += 3

    # C) Mali Saglik (Max 8)
    if borc_ozkaynak is not None and borc_ozkaynak <= 1.2:
        puan += 4
    elif borc_ozkaynak is not None and borc_ozkaynak <= 2.0:
        puan += 2

    if cari_oran is not None and cari_oran >= 1.4:
        puan += 4
    elif cari_oran is not None and cari_oran >= 1.0:
        puan += 2

    # D) Ciro Buyumesi (Max 7)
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
    return stop, hedef_2r, hedef_3r, risk_yuzde


# =============================================================================
# 6. PORTFOY KORUMA KALKANI (FIYAT + CANLI KAP/VBTS HABER KALKANI)
# =============================================================================
def portfoy_kontrol_et(hisse_haritasi, hafiza, bugun_str):
    bugun_alarmlar = set(hafiza["portfoy_alarmlar"].get(bugun_str, []))
    gorulen_haberler = hafiza.setdefault("portfoy_gorulen_haberler", {})
    yeni_mesajlar = []

    for sembol, bilgi in PORTFOY.items():
        tip = bilgi.get("tip", "trade").upper()
        veri = hisse_haritasi.get(sembol)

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

        haberler = canli_haberleri_cek(sembol, limit=4, sadece_kritik=True)
        for haber in haberler:
            haber_anahtar = f"{sembol}|{haber['baslik'][:120]}"
            if haber_anahtar in gorulen_haberler:
                continue

            baslik_kucuk = haber["baslik"].lower()
            eslesen_etiketler = [
                etiket
                for kelimeler, etiket, _ in KIRMIZI_BAYRAK_KURALLARI
                if any(k in baslik_kucuk for k in kelimeler)
            ]
            if not eslesen_etiketler:
                continue

            gorulen_haberler[haber_anahtar] = bugun_str
            ana_etiket = eslesen_etiketler[0]
            gunluk_haber_anahtar = f"{sembol}_HABER_{ana_etiket}"

            if gunluk_haber_anahtar not in bugun_alarmlar:
                yeni_mesajlar.append(
                    f"📢 <b>KAP / HABER KIRMIZI BAYRAK ({sembol} | {tip})</b>\n"
                    f"Tür: <b>{html.escape(', '.join(eslesen_etiketler))}</b>\n"
                    f"Başlık: <i>{html.escape(haber['baslik'])}</i>\n"
                    f"Kaynak: {html.escape(haber['kaynak'])} ({html.escape(haber['tarih'])})"
                )
                bugun_alarmlar.add(gunluk_haber_anahtar)

    hafiza["portfoy_alarmlar"][bugun_str] = list(bugun_alarmlar)
    if yeni_mesajlar:
        telegram_gonder("📌 <b>PORTFÖY KORUMA ALARMI</b>\n\n" + "\n\n".join(yeni_mesajlar))
        print(f"[Portfoy] {len(yeni_mesajlar)} yeni koruma uyarisi gonderildi.")
    else:
        print(f"[Portfoy] Yeni alarm yok (Bugun daha once gonderilen alarm sayisi: {len(bugun_alarmlar)}).")


# =============================================================================
# 7. GUN SONU OZETI VE CUMA HAFTALIK KARNE
# =============================================================================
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
    for k in kayitlar:
        sembol = k["sembol"]
        giris = sayi(k["fiyat"])
        guncel = sayi(hisse_haritasi.get(sembol, {}).get("close"))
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

    mesaj = (
        f"📋 <b>HAFTALIK SİNYAL DENETİM KARNESİ</b>\n\n"
        f"• Toplam Sinyal: <b>{len(sonuclar)}</b>\n"
        f"• Pozitif Kapanan: <b>{kazanan}</b> (Başarı: <b>%{basari_orani:.1f}</b>)\n"
        f"• Ortalama Getiri: <b>{ort_getiri:+.2f}%</b>\n"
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

    print(f"[Baslatildi] {simdi.strftime('%Y-%m-%d %H:%M TSI')}")
    hafiza = hafiza_yukle()

    xu100 = xu100_cek()
    rejim, esik_puan, rejim_ozet = piyasa_rejimi_hesapla(xu100)

    ham_hisseler = bist_hisselerini_cek()
    hisse_haritasi = {h["name"]: h for h in ham_hisseler}

    # Veri kalitesi teshisi (GitHub Actions loglarinda gorunur)
    dolu_cmf = sum(1 for h in ham_hisseler if h.get("ChaikinMoneyFlow") is not None)
    dolu_mfi = sum(1 for h in ham_hisseler if h.get("MoneyFlow") is not None)
    dolu_rvol_1g = sum(1 for h in ham_hisseler if h.get("relative_volume_10d_calc") is not None)
    dolu_rvol_1s = sum(1 for h in ham_hisseler if h.get("relative_volume_10d_calc|60") is not None)
    print(
        f"[Teshis] Toplam BIST: {len(ham_hisseler)} | "
        f"CMF dolu: {dolu_cmf} | MFI dolu: {dolu_mfi} | "
        f"RVOL(1G) dolu: {dolu_rvol_1g} | RVOL(1S) dolu: {dolu_rvol_1s}"
    )

    # 1) Portfoy koruma + canli haber kirmizi bayrak alarmlari
    portfoy_kontrol_et(hisse_haritasi, hafiza, bugun_str)

    # 2) Tum BIST hisselerini 5M TL hacim ve 500M TL piyasa degeri filtresinden gecir
    analiz_listesi = []
    for v in ham_hisseler:
        fiyat = sayi(v.get("close"))
        hacim_lot = sayi(v.get("volume"))
        hacim_tl = fiyat * hacim_lot
        piyasa_degeri = sayi(v.get("market_cap_basic"))

        aktif_hacim_esigi = (MIN_GUNLUK_HACIM_TL * 0.4) if sabah_seansi else MIN_GUNLUK_HACIM_TL
        if hacim_tl < aktif_hacim_esigi or piyasa_degeri < MIN_PIYASA_DEGERI_TL:
            continue

        tek_puan, tek_etiket = teknik_puanla(v)
        akis = para_akisi_puanla(v, sabah_seansi)
        tem_puan, tem_uyari = temel_puanla(v)

        if not sabah_seansi and hacim_tl < SIG_HACIM_UYARI_ESIGI:
            tem_uyari.append(f"Sığ Hacim ({hacim_tl / 1_000_000:.1f}M TL)")

        on_puan = tek_puan + akis["puan"] + tem_puan  # Max 90

        analiz_listesi.append({
            "sembol": v["name"],
            "aciklama": v.get("description") or v["name"],
            "sektor": v.get("sector") or "Bilinmiyor",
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
    print(f"[Teshis] Likiditeyi gecen: {len(analiz_listesi)} | Rejim: {rejim} | Esik: {esik_puan}")
    for x in en_yuksek_5:
        print(
            f"  -> {x['sembol']}: OnSkor={x['on_puan']} "
            f"(Tek={x['tek_puan']}, Akis={x['akis']['puan']}, Tem={x['tem_puan']}) | "
            f"CMF={x['akis']['cmf']:.2f} | MFI={x['akis']['mfi']:.0f} | "
            f"RVOL({x['akis']['rvol_tipi']})={x['akis']['rvol']:.2f}x"
        )

    # 3) Gun Sonu Ozeti & Cuma Haftalik Karne (18:10-19:00 TSI arasi gunde 1 kez)
    if gun_sonu_penceresi:
        if hafiza.get("gun_sonu_gonderildi") != bugun_str:
            gun_sonu_ozeti_gonder(rejim_ozet, analiz_listesi, hisse_haritasi, bugun_str)
            hafiza["gun_sonu_gonderildi"] = bugun_str

        if simdi.weekday() == 4 and hafiza.get("haftalik_karne_gonderildi") != hafta_str:
            haftalik_karne_gonder(hafiza, hisse_haritasi)
            hafiza["haftalik_karne_gonderildi"] = hafta_str

        hafiza_kaydet(hafiza, bugun_str)
        print("[Tamamlandi] Gun sonu akisi bitti.")
        return

    # 4) Seans Ici Sinyal Secimi
    bugun_gonderilenler = hafiza["gunluk_sinyaller"].setdefault(bugun_str, {})
    adaylar = [
        x for x in analiz_listesi
        if x["sembol"] not in bugun_gonderilenler
        and not x["akis"]["dagitim_riski"]
        and x["akis"]["cmf"] > -0.02
        and x["on_puan"] >= (esik_puan - 8)
    ]
    adaylar.sort(key=lambda x: x["on_puan"], reverse=True)
    print(f"[Teshis] Gemini on elemesine giren aday sayisi: {len(adaylar)}")

    gonderilen_sayisi = 0
    for aday in adaylar[: MAX_SEANS_ICI_SINYAL * 2]:
        if gonderilen_sayisi >= MAX_SEANS_ICI_SINYAL:
            break

        haber_puan, haber_yorum, haber_uyarilari = gemini_katalizor_puanla(
            aday["sembol"], aday["aciklama"], aday["sektor"], aday["ham"]
        )
        toplam_puan = max(0, min(100, aday["on_puan"] + haber_puan))
        print(f"  [Aday] {aday['sembol']}: OnSkor={aday['on_puan']} + Haber={haber_puan:+d} => Toplam={toplam_puan} (Esik={esik_puan})")

        if toplam_puan < esik_puan:
            continue

        tum_uyarilar = list(dict.fromkeys(aday["uyarilar"] + haber_uyarilari))
        stop, hedef_2r, hedef_3r, risk_yuzde = risk_ve_hedef_hesapla(aday["fiyat"], aday["atr"])
        akis = aday["akis"]

        etiket_str = ", ".join(aday["etiketler"]) if aday["etiketler"] else "Standart Trend"
        uyari_satiri = f"\n⚠️ <b>Risk Notu:</b> {html.escape(', '.join(tum_uyarilar))}" if tum_uyarilar else ""
        yorum_satiri = f"\n📰 <b>Haber / AI ({haber_puan:+d}):</b> {html.escape(haber_yorum)}" if haber_yorum else ""

        mesaj = (
            f"🚀 <b>BIST SİNYAL: {html.escape(aday['sembol'])}</b> ({html.escape(aday['sektor'])})\n"
            f"<i>{html.escape(aday['aciklama'])}</i>\n\n"
            f"💵 <b>Fiyat:</b> <code>{aday['fiyat']:.2f} TL</code> ({aday['degisim']:+.2f}%)\n"
            f"⭐ <b>Toplam Puan:</b> <b>{toplam_puan}/100</b> "
            f"(Tek: {aday['tek_puan']}/35 | Akış: {akis['puan']}/20 | Tem: {aday['tem_puan']}/35)\n"
            f"💰 <b>Para Akışı:</b> CMF <code>{akis['cmf']:.2f}</code> | "
            f"MFI <code>{akis['mfi']:.0f}</code> | RVOL({akis['rvol_tipi']}) <code>{akis['rvol']:.2f}x</code>\n"
            f"🏷️ <b>Öne Çıkan:</b> {html.escape(etiket_str)}\n\n"
            f"🛑 <b>Stop (ATR):</b> <code>{stop:.2f} TL</code> (-%{risk_yuzde:.1f})\n"
            f"🎯 <b>1. Hedef (2R):</b> <code>{hedef_2r:.2f} TL</code> <i>(%50 kâr al + stopu maliyete çek)</i>\n"
            f"🎯 <b>2. Hedef (3R):</b> <code>{hedef_3r:.2f} TL</code>"
            f"{uyari_satiri}"
            f"{yorum_satiri}"
        )

        if telegram_gonder(mesaj):
            bugun_gonderilenler[aday["sembol"]] = {
                "fiyat": aday["fiyat"],
                "puan": toplam_puan,
                "stop": round(stop, 2),
                "hedef_2r": round(hedef_2r, 2),
            }
            hafiza["haftalik_kayitlar"].append({
                "tarih": bugun_str,
                "sembol": aday["sembol"],
                "fiyat": aday["fiyat"],
                "puan": toplam_puan,
            })
            gonderilen_sayisi += 1

    hafiza_kaydet(hafiza, bugun_str)
    print(f"[Tamamlandi] Rejim: {rejim} | Esik: {esik_puan} | Gonderilen yeni sinyal: {gonderilen_sayisi}")


if __name__ == "__main__":
    ana_calistir()
