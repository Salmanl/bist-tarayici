import html
import json
import os
import time
from datetime import datetime, timedelta, timezone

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

# Tarama filtreleri (tek yerden kolayca degistirebilirsin)
MIN_GUNLUK_HACIM_TL = 25_000_000       # Sig tahtalari eler (25 Milyon TL)
MIN_PIYASA_DEGERI_TL = 1_500_000_000   # Cok kucuk/spekulatif tahtalari eler (1.5 Milyar TL)
MAX_SEANS_ICI_SINYAL = 5               # Tek calistirmada en fazla kac yeni sinyal gitsin
STOP_LOSS_YUZDE = 6.0                  # Portfoy sabit zarar kes (%)
IZ_SUREN_STOP_YUZDE = 7.0              # +%10 kar sonrasi zirveden dusus uyarisi (%)

# Mevcut portfoyun (cekirdek = uzun vade, trade = kisa vadeli kuralli islem)
PORTFOY = {
    "CELHA": {"adet": 18,  "maliyet": 31.968,  "tip": "trade"},
    "ENJSA": {"adet": 37,  "maliyet": 100.900, "tip": "cekirdek"},
    "KTLEV": {"adet": 300, "maliyet": 14.320,  "tip": "trade"},
    "MPARK": {"adet": 11,  "maliyet": 446.000, "tip": "cekirdek"},
    "PGSUS": {"adet": 10,  "maliyet": 153.400, "tip": "cekirdek"},
    "THYAO": {"adet": 9,   "maliyet": 322.750, "tip": "cekirdek"},
}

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
    # Eski gunluk kayitlari 14 gunden sonra temizle (dosya sismesin)
    sinir_tarih = (simdi_tsi() - timedelta(days=14)).strftime("%Y-%m-%d")
    hafiza["gunluk_sinyaller"] = {
        t: v for t, v in hafiza["gunluk_sinyaller"].items() if t >= sinir_tarih
    }
    hafiza["portfoy_alarmlar"] = {
        t: v for t, v in hafiza["portfoy_alarmlar"].items() if t >= sinir_tarih
    }
    hafiza["haftalik_kayitlar"] = [
        k for k in hafiza["haftalik_kayitlar"] if k.get("tarih", "") >= sinir_tarih
    ]
    with open(HAFIZA_DOSYASI, "w", encoding="utf-8") as f:
        json.dump(hafiza, f, ensure_ascii=False, indent=2)


def telegram_gonder(mesaj):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("[Telegram] Token veya Chat ID eksik, konsola yaziliyor:\n", mesaj)
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    # Telegram 4096 karakter siniri icin guvenli parcalama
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
                print(f"[Telegram] Hata ({r.status_code}): {r.text}")
                basarili = False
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
        return "BELIRSIZ", 75, "XU100 verisi alinamadi (Varsayilan esik: 75)"

    if fiyat > ema20 and ema20 > ema50:
        rejim, esik, ikon = "GÜÇLÜ BOĞA", 70, "🟢"
    elif fiyat < ema20 and fiyat < ema50:
        rejim, esik, ikon = "ZAYIF / AYI", 82, "🔴"
    else:
        rejim, esik, ikon = "SEÇİCİ / YATAY", 75, "🟡"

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
# 4. 100 PUANLIK SKOR MOTORU (35 TEKNIK + 20 PARA AKISI + 35 TEMEL + 10 HABER)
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
            puan += 10
        elif fiyat > ema20:
            puan += 5
    elif ema20 > 0 and fiyat > ema20:
        puan += 6

    # B) Trend Gucu ADX + Yon (Max 8)
    if adx >= 20 and di_pos > di_neg:
        puan += 8
    elif adx >= 15 and di_pos > di_neg:
        puan += 4

    # C) RSI Dengesi + Asiri Uzama Kontrolu (Max 12)
    if 52 <= rsi <= 68:
        puan += 8
    elif 45 <= rsi < 52 or 68 < rsi <= 74:
        puan += 4
    elif rsi > 78:
        puan -= 4
        etiketler.append("RSI Şişkin")

    # Fiyatin EMA20'den asiri uzaklasmasi (kovalama riski)
    if ema20 > 0:
        uzama_orani = (fiyat - ema20) / ema20
        if 0.0 <= uzama_orani <= 0.08:
            puan += 4
        elif uzama_orani > 0.14:
            puan -= 5
            etiketler.append("EMA20'den Uzamış")

    return max(0, min(35, puan)), etiketler


def para_akisi_puanla(v, sabah_seansi):
    puan = 0
    etiketler = []

    cmf = v.get("ChaikinMoneyFlow")
    mfi = v.get("MoneyFlow")
    rvol_gun = sayi(v.get("relative_volume_10d_calc"))
    rvol_saat = sayi(v.get("relative_volume_10d_calc|60"))
    aktif_rvol = rvol_saat if sabah_seansi else rvol_gun

    # A) CMF - Kurumsal Toplama / Dagitim (Max 8, Min -5)
    cmf_val = sayi(cmf, 0.0)
    if cmf is not None:
        if cmf_val >= 0.15:
            puan += 8
            etiketler.append("Güçlü CMF")
        elif cmf_val >= 0.05:
            puan += 4
        elif cmf_val <= -0.05:
            puan -= 5
            etiketler.append("Para Çıkışı")

    # B) MFI - Hacim Agirlikli Momentum (Max 5, Min -3)
    mfi_val = sayi(mfi, 50.0)
    if mfi is not None:
        if 55 <= mfi_val <= 78:
            puan += 5
        elif 45 <= mfi_val < 55:
            puan += 2
        elif mfi_val > 82:
            puan -= 3
            etiketler.append("MFI Aşırı Alım")

    # C) RVOL + Kapanis Gucu (Boga Tuzagi Filtresi) (Max 7, Min -6)
    high = sayi(v.get("high"))
    low = sayi(v.get("low"))
    close = sayi(v.get("close"))
    kapanis_gucu = (close - low) / (high - low) if (high - low) > 0 else 0.5

    dagitim_riski = False
    if aktif_rvol >= 2.0 and kapanis_gucu >= 0.65:
        puan += 7
        etiketler.append("Hacim Patlaması")
    elif aktif_rvol >= 1.5 and kapanis_gucu >= 0.55:
        puan += 4
    elif aktif_rvol >= 2.0 and kapanis_gucu < 0.35:
        puan -= 6
        dagitim_riski = True
        etiketler.append("Dağıtım Riski")

    return {
        "puan": max(-10, min(20, puan)),
        "cmf": cmf_val,
        "mfi": mfi_val,
        "rvol": aktif_rvol,
        "rvol_tipi": "1S" if sabah_seansi else "1G",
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
    elif fk is not None and 15 < fk <= 25:
        puan += 2

    if fd_favok is not None and 0 < fd_favok <= 10:
        puan += 5
    elif fd_favok is not None and 10 < fd_favok <= 15:
        puan += 2

    # B) Karlilik (Max 10)
    if roe is not None and roe >= 25:
        puan += 5
    elif roe is not None and roe >= 15:
        puan += 3

    if faaliyet_marji is not None and faaliyet_marji >= 15:
        puan += 5
    elif faaliyet_marji is not None and faaliyet_marji >= 8:
        puan += 2

    # C) Mali Saglik (Max 8)
    if borc_ozkaynak is not None and borc_ozkaynak <= 1.0:
        puan += 4
    elif borc_ozkaynak is not None and borc_ozkaynak <= 1.8:
        puan += 2

    if cari_oran is not None and cari_oran >= 1.5:
        puan += 4
    elif cari_oran is not None and cari_oran >= 1.1:
        puan += 2

    # D) Ciro Buyumesi (Max 7)
    if ciro_buyume is not None and ciro_buyume >= 45:
        puan += 7
    elif ciro_buyume is not None and ciro_buyume >= 25:
        puan += 4

    # Halka Aciklik Risk Kontrolu
    halka_acik = sayi(v.get("float_shares_outstanding"))
    toplam_pay = sayi(v.get("total_shares_outstanding_fundamental"))
    if halka_acik > 0 and toplam_pay > 0:
        aciklik_orani = (halka_acik / toplam_pay) * 100
        if aciklik_orani >= 75:
            uyarilar.append(f"Yüksek Halka Açıklık (%{aciklik_orani:.0f})")

    return max(0, min(35, puan)), uyarilar


def gemini_katalizor_puanla(sembol, aciklama, sektor, v):
    if not GEMINI_API_KEY or genai is None:
        return 0, ""

    prompt = (
        f"Borsa Istanbul hissesi {sembol} ({aciklama}, Sektor: {sektor}) icin "
        f"kisa temel/sektor riski degerlendirmesi yap. "
        f"Guncel F/K: {v.get('price_earnings_ttm')}, ROE: {v.get('return_on_equity')}, "
        f"Gunluk degisim: %{sayi(v.get('change')):.2f}. "
        f"Sadece su JSON formatinda yanit ver, baska metin ekleme: "
        f'{{"puan": 0, "yorum": "Tek kisa Turkce cumle"}} '
        f"(puan -10 ile +10 arasi tam sayi olsun; spekulatif/manipulatif risk varsa negatif, "
        f"guclu kurumsal/defansif yapi varsa pozitif ver)."
    )
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        resp = client.models.generate_content(model=GEMINI_MODEL, contents=prompt)
        metin = (resp.text or "").strip()
        bas = metin.find("{")
        son = metin.rfind("}")
        if bas != -1 and son != -1:
            veri = json.loads(metin[bas : son + 1])
            puan = max(-10, min(10, int(veri.get("puan", 0))))
            yorum = str(veri.get("yorum", "")).strip()[:160]
            return puan, yorum
    except Exception as e:
        print(f"[Gemini] {sembol} puanlama atlandi: {e}")
    return 0, ""


def risk_ve_hedef_hesapla(fiyat, atr):
    aktif_atr = atr if atr > 0 else fiyat * 0.03
    stop = max(0.01, fiyat - (2.0 * aktif_atr))
    risk = max(0.01, fiyat - stop)
    hedef_2r = fiyat + (2.0 * risk)
    hedef_3r = fiyat + (3.0 * risk)
    risk_yuzde = (risk / fiyat) * 100
    return stop, hedef_2r, hedef_3r, risk_yuzde


# =============================================================================
# 5. PORTFOY KORUMA KALKANI
# =============================================================================
def portfoy_kontrol_et(hisse_haritasi, hafiza, bugun_str):
    bugun_alarmlar = set(hafiza["portfoy_alarmlar"].get(bugun_str, []))
    yeni_mesajlar = []

    for sembol, bilgi in PORTFOY.items():
        veri = hisse_haritasi.get(sembol)
        if not veri:
            continue

        fiyat = sayi(veri.get("close"))
        ema20 = sayi(veri.get("EMA20"))
        maliyet = bilgi["maliyet"]
        adet = bilgi["adet"]
        tip = bilgi.get("tip", "trade").upper()

        if fiyat <= 0:
            continue

        kz_yuzde = ((fiyat - maliyet) / maliyet) * 100
        kz_tl = (fiyat - maliyet) * adet

        # Zirve takibi (iz suren stop icin)
        eski_zirve = sayi(hafiza["portfoy_zirveler"].get(sembol), maliyet)
        guncel_zirve = max(eski_zirve, fiyat)
        hafiza["portfoy_zirveler"][sembol] = round(guncel_zirve, 4)

        # 1) Sabit -%6 Stop-Loss Uyarisi
        stop_anahtar = f"{sembol}_STOP"
        if kz_yuzde <= -STOP_LOSS_YUZDE and stop_anahtar not in bugun_alarmlar:
            yeni_mesajlar.append(
                f"🚨 <b>STOP-LOSS UYARISI ({sembol} | {tip})</b>\n"
                f"Fiyat: <code>{fiyat:.2f} TL</code> | Maliyet: <code>{maliyet:.2f} TL</code>\n"
                f"Durum: <b>{kz_yuzde:+.2f}%</b> ({kz_tl:+,.0f} TL) — -%{STOP_LOSS_YUZDE:.0f} sınırı aşıldı."
            )
            bugun_alarmlar.add(stop_anahtar)

        # 2) Iz Suren Stop (En az +%10 kar gordukten sonra zirveden -%7 geri cekilme)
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

        # 3) EMA20 Trend Kirilimi Uyarisi
        ema_anahtar = f"{sembol}_EMA20"
        if ema20 > 0 and fiyat < ema20 and ema_anahtar not in bugun_alarmlar:
            yeni_mesajlar.append(
                f"⚠️ <b>EMA20 ALTI SEYİR ({sembol} | {tip})</b>\n"
                f"Fiyat: <code>{fiyat:.2f} TL</code> | EMA20: <code>{ema20:.2f} TL</code> | K/Z: <b>{kz_yuzde:+.2f}%</b>"
            )
            bugun_alarmlar.add(ema_anahtar)

    hafiza["portfoy_alarmlar"][bugun_str] = list(bugun_alarmlar)
    if yeni_mesajlar:
        telegram_gonder("📌 <b>PORTFÖY KORUMA ALARMI</b>\n\n" + "\n\n".join(yeni_mesajlar))


# =============================================================================
# 6. GUN SONU OZETI VE CUMA HAFTALIK KARNE
# =============================================================================
def gun_sonu_ozeti_gonder(rejim_ozet, analiz_listesi, hisse_haritasi, bugun_str):
    # En yuksek puanli ilk 5
    en_iyiler = sorted(analiz_listesi, key=lambda x: x["on_puan"], reverse=True)[:5]

    # Kurumsal para girisi liderleri (dagitim tuzagi olmayan, RVOL >= 1.4 ve CMF > 0.05)
    para_liderleri = [
        x for x in analiz_listesi
        if not x["akis"]["dagitim_riski"] and x["akis"]["cmf"] >= 0.05 and x["akis"]["rvol"] >= 1.4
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

    # Portfoy ozeti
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
# 7. ANA CALISTIRMA AKISI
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

    # 1) Portfoy koruma alarmlari (hacim filtresinden bagimsiz her zaman calisir)
    portfoy_kontrol_et(hisse_haritasi, hafiza, bugun_str)

    # 2) Tum BIST hisselerini likidite + puanlama suzgecinden gecir
    analiz_listesi = []
    for v in ham_hisseler:
        fiyat = sayi(v.get("close"))
        hacim_lot = sayi(v.get("volume"))
        hacim_tl = fiyat * hacim_lot
        piyasa_degeri = sayi(v.get("market_cap_basic"))

        # Sabahlari gunluk TL hacim birikmedigi icin 14:30 oncesi esigi yariya esnetiyoruz
        aktif_hacim_esigi = (MIN_GUNLUK_HACIM_TL * 0.4) if sabah_seansi else MIN_GUNLUK_HACIM_TL
        if hacim_tl < aktif_hacim_esigi or piyasa_degeri < MIN_PIYASA_DEGERI_TL:
            continue

        tek_puan, tek_etiket = teknik_puanla(v)
        akis = para_akisi_puanla(v, sabah_seansi)
        tem_puan, tem_uyari = temel_puanla(v)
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

    # 4) Seans Ici Sinyal Secimi (Dagitim riski olanlar ve negatif CMF otomatik elenir)
    bugun_gonderilenler = hafiza["gunluk_sinyaller"].setdefault(bugun_str, {})
    adaylar = [
        x for x in analiz_listesi
        if x["sembol"] not in bugun_gonderilenler
        and not x["akis"]["dagitim_riski"]
        and x["akis"]["cmf"] > 0.0
        and x["on_puan"] >= (esik_puan - 5)
    ]
    adaylar.sort(key=lambda x: x["on_puan"], reverse=True)

    gonderilen_sayisi = 0
    for aday in adaylar[: MAX_SEANS_ICI_SINYAL * 2]:
        if gonderilen_sayisi >= MAX_SEANS_ICI_SINYAL:
            break

        haber_puan, haber_yorum = gemini_katalizor_puanla(
            aday["sembol"], aday["aciklama"], aday["sektor"], aday["ham"]
        )
        toplam_puan = max(0, min(100, aday["on_puan"] + haber_puan))

        if toplam_puan < esik_puan:
            continue

        stop, hedef_2r, hedef_3r, risk_yuzde = risk_ve_hedef_hesapla(aday["fiyat"], aday["atr"])
        akis = aday["akis"]

        etiket_str = ", ".join(aday["etiketler"]) if aday["etiketler"] else "Standart Trend"
        uyari_satiri = f"\n⚠️ <b>Risk Notu:</b> {html.escape(', '.join(aday['uyarilar']))}" if aday["uyarilar"] else ""
        yorum_satiri = f"\n🤖 <b>AI Notu ({haber_puan:+d}):</b> {html.escape(haber_yorum)}" if haber_yorum else ""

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
