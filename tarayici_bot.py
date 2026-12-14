import json
import os
import urllib.parse
from datetime import datetime, timedelta, timezone

import feedparser
import pandas as pd
import requests
from google import genai

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# --- GENEL AYARLAR ---
MIN_HACIM_MILYON = 5        # En az 5 milyon TL günlük hacim
MIN_PIYASA_DEGERI_MLR = 0.5 # En az 500 milyon TL piyasa değeri
TOP_N = 15                  # Haber analizi yapılacak lider hisse sayısı
HAFIZA_DOSYASI = "gonderilenler.json"

# --- KENDİ PORTFÖYÜN (OTOMATİK %6 STOP + İZ SÜREN STOP + EMA20 TAKİBİ) ---
PORTFOY = {
    "CELHA": {"maliyet": 31.968, "adet": 18},
    "ENJSA": {"maliyet": 100.900, "adet": 37},
    "KTLEV": {"maliyet": 14.320, "adet": 300},
    "MPARK": {"maliyet": 446.000, "adet": 11},
    "PGSUS": {"maliyet": 153.400, "adet": 10},
    "THYAO": {"maliyet": 322.750, "adet": 9},
}


def hafiza_yukle(bugun, hafta_id):
    veri = {}
    if os.path.exists(HAFIZA_DOSYASI):
        try:
            with open(HAFIZA_DOSYASI, "r", encoding="utf-8") as f:
                veri = json.load(f)
        except Exception:
            veri = {}

    # Portföy zirve fiyatları (gün değişse de sıfırlanmaz)
    portfoy_zirveler = veri.get("portfoy_zirveler", {})

    # Haftalık karne takibi (sadece yeni haftada sıfırlanır)
    haftalik = veri.get("haftalik_takip", {})
    if haftalik.get("hafta") != hafta_id:
        haftalik = {
            "hafta": hafta_id,
            "karne_gonderildi": False,
            "sinyaller": {},
        }

    # Günlük veriler (yeni günde sıfırlanır)
    if veri.get("tarih") == bugun:
        return {
            "tarih": bugun,
            "hisseler": veri.get("hisseler", []),
            "portfoy_uyarilari": veri.get("portfoy_uyarilari", []),
            "gun_sonu_gonderildi": veri.get("gun_sonu_gonderildi", False),
            "portfoy_zirveler": portfoy_zirveler,
            "haftalik_takip": haftalik,
        }

    return {
        "tarih": bugun,
        "hisseler": [],
        "portfoy_uyarilari": [],
        "gun_sonu_gonderildi": False,
        "portfoy_zirveler": portfoy_zirveler,
        "haftalik_takip": haftalik,
    }


def hafiza_kaydet(veri):
    with open(HAFIZA_DOSYASI, "w", encoding="utf-8") as f:
        json.dump(veri, f, ensure_ascii=False, indent=2)


def telegram_gonder(mesaj):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("HATA: TELEGRAM_TOKEN veya TELEGRAM_CHAT_ID eksik.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": mesaj,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = requests.post(url, json=payload, timeout=15)
    print("Telegram yanıtı:", resp.status_code, resp.text)
    return resp.status_code == 200


def xu100_rejimi_cek(url, headers):
    rejim = {
        "perf_1m": 0.0,
        "degisim": 0.0,
        "riskli": False,
        "etiket": "🟢 Piyasa Normal (Boğa)",
        "esik": 65,
    }
    try:
        xu_payload = {
            "symbols": {"tickers": ["BIST:XU100"], "query": {"types": []}},
            "columns": ["close", "change", "EMA20", "EMA50", "Perf.1M"],
        }
        resp = requests.post(url, json=xu_payload, headers=headers, timeout=15)
        if resp.status_code == 200:
            data = resp.json().get("data", [])
            if data:
                d = data[0]["d"]
                close = float(d[0]) if d[0] is not None else 0.0
                deg = float(d[1]) if d[1] is not None else 0.0
                ema20 = float(d[2]) if d[2] is not None else 0.0
                ema50 = float(d[3]) if d[3] is not None else 0.0
                perf_1m = float(d[4]) if d[4] is not None else 0.0

                rejim["perf_1m"] = perf_1m
                rejim["degisim"] = round(deg, 2)

                if (ema50 and close < ema50) or deg <= -2.0:
                    rejim["riskli"] = True
                    rejim["etiket"] = f"⚠️ PİYASA DİKKAT / AYI REJİMİ (XU100: %{round(deg, 2)})"
                    rejim["esik"] = 75
                elif ema20 and close < ema20:
                    rejim["etiket"] = f"🟡 Piyasa Temkinli (XU100: %{round(deg, 2)})"
                    rejim["esik"] = 70
                else:
                    rejim["etiket"] = f"🟢 Piyasa Pozitif (XU100: %{round(deg, 2)})"
    except Exception as e:
        print(f"XU100 rejim hatası: {e}")
    return rejim


def tradingview_bist_cek(simdi_ts):
    url = "https://scanner.tradingview.com/turkey/scan"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Content-Type": "application/json",
    }

    rejim = xu100_rejimi_cek(url, headers)
    xu100_perf_1m = rejim["perf_1m"]

    columns = [
        "name", "close", "change", "volume", "average_volume_30d_calc",
        "Value.Traded", "EMA10", "EMA20", "EMA50", "EMA200", "RSI",
        "Perf.1M", "Recommend.All", "Recommend.All|1W",
        "price_earnings_ttm", "enterprise_value_ebitda_ttm", "return_on_equity",
        "total_revenue_yoy_growth_ttm",
        "SMA50", "SMA150", "SMA200",
        "price_52_week_high", "price_52_week_low", "debt_to_equity",
        "ATR", "ADX", "MACD.macd", "MACD.signal",
        "current_ratio", "net_margin", "market_cap_basic", "sector",
        "float_shares_outstanding", "total_shares_outstanding_fundamental",
        "earnings_release_next_date",
    ]
    payload = {
        "filter": [
            {"left": "exchange", "operation": "equal", "right": "BIST"},
            {"left": "type", "operation": "in_range", "right": ["stock", "dr"]},
        ],
        "options": {"lang": "tr"},
        "markets": ["turkey"],
        "columns": columns,
        "sort": {"sortBy": "Value.Traded", "sortOrder": "desc"},
        "range": [0, 1000],
    }

    resp = requests.post(url, json=payload, headers=headers, timeout=20)
    resp.raise_for_status()
    rows = resp.json().get("data", [])

    kayitlar = []
    portfoy_verileri = {}
    tum_fiyatlar = {}
    sektor_istatistik = {}

    for row in rows:
        d = row.get("d", [])
        if len(d) < len(columns) or d[1] is None:
            continue

        kod = d[0]
        fiyat = float(d[1])
        gunluk_deg = float(d[2]) if d[2] is not None else 0.0
        hacim = float(d[3]) if d[3] is not None else 0.0
        ort_hacim_30 = float(d[4]) if d[4] is not None else 0.0
        tl_hacim = float(d[5]) if d[5] is not None else (fiyat * hacim)

        tum_fiyatlar[kod] = round(fiyat, 2)

        ema10, ema20, ema50, ema200 = d[6], d[7], d[8], d[9]
        rsi = float(d[10]) if d[10] is not None else None
        perf_1m = float(d[11]) if d[11] is not None else 0.0
        tv_rating = float(d[12]) if d[12] is not None else 0.0
        tv_haftalik = float(d[13]) if d[13] is not None else 0.0

        fk = float(d[14]) if d[14] is not None else None
        fd_favok = float(d[15]) if d[15] is not None else None
        roe = float(d[16]) if d[16] is not None else None
        gelir_buyume = float(d[17]) if d[17] is not None else None

        sma50, sma150, sma200 = d[18], d[19], d[20]
        high_52w = float(d[21]) if d[21] is not None else None
        low_52w = float(d[22]) if d[22] is not None else None
        borc_ozsermaye = float(d[23]) if d[23] is not None else None

        atr = float(d[24]) if d[24] is not None else None
        adx = float(d[25]) if d[25] is not None else None
        macd_val = float(d[26]) if d[26] is not None else None
        macd_sig = float(d[27]) if d[27] is not None else None
        cari_oran = float(d[28]) if d[28] is not None else None
        net_kar_marji = float(d[29]) if d[29] is not None else None
        piyasa_degeri = float(d[30]) if d[30] is not None else 0.0
        sektor = d[31] if d[31] else "Diğer"

        dolasim_lot = float(d[32]) if d[32] is not None else None
        toplam_lot = float(d[33]) if d[33] is not None else None
        bilanco_ts = float(d[34]) if d[34] is not None else None

        # Sektörel para girişi istatistiği (en az 5M TL hacimli hisseler)
        if tl_hacim >= 5_000_000 and sektor != "Diğer":
            s_obj = sektor_istatistik.setdefault(sektor, {"hacim": 0.0, "deg_toplam": 0.0, "adet": 0})
            s_obj["hacim"] += tl_hacim
            s_obj["deg_toplam"] += gunluk_deg
            s_obj["adet"] += 1

        if kod in PORTFOY:
            portfoy_verileri[kod] = {
                "fiyat": round(fiyat, 2),
                "degisim": round(gunluk_deg, 2),
                "ema20": round(float(ema20), 2) if ema20 else None,
                "grafik": f"https://tr.tradingview.com/chart/?symbol=BIST:{kod}",
            }

        if tl_hacim < (MIN_HACIM_MILYON * 1_000_000):
            continue
        if piyasa_degeri > 0 and piyasa_degeri < (MIN_PIYASA_DEGERI_MLR * 1_000_000_000):
            continue

        # Bilanço tarihi koruması (önümüzdeki 3 gün içinde mi?)
        bilanco_yakin = False
        if bilanco_ts and 0 <= (bilanco_ts - simdi_ts) <= (3 * 86400):
            bilanco_yakin = True

        # Halka açıklık oranı ve fiili dolaşım lot analizi
        halka_aciklik = None
        dolasim_lot_m = None
        lot_riskli = False
        if dolasim_lot and toplam_lot and toplam_lot > 0:
            halka_aciklik = round((dolasim_lot / toplam_lot) * 100, 1)
            dolasim_lot_m = round(dolasim_lot / 1_000_000, 1)
            if halka_aciklik < 15 or halka_aciklik > 80 or dolasim_lot_m < 5:
                lot_riskli = True

        hacim_orani = (hacim / ort_hacim_30) if ort_hacim_30 > 0 else 1.0
        goreceli_guc = perf_1m - xu100_perf_1m

        minervini_uygun = False
        if all(v is not None for v in [sma50, sma150, sma200, high_52w, low_52w]):
            if (
                fiyat > sma50 > sma150 > sma200
                and fiyat >= low_52w * 1.30
                and fiyat >= high_52w * 0.75
            ):
                minervini_uygun = True

        uzamis = False
        if (ema20 and fiyat > ema20 * 1.13) or gunluk_deg >= 8.0:
            uzamis = True

        if atr and atr > 0:
            stop_loss = round(max(0.01, fiyat - (2.0 * atr)), 2)
        else:
            stop_loss = round(fiyat * 0.94, 2)
        risk = max(0.01, fiyat - stop_loss)
        hedef_2r = round(fiyat + (2.0 * risk), 2)

        zirve_uzaklik = (
            round(((fiyat - high_52w) / high_52w) * 100, 1)
            if (high_52w and high_52w > 0)
            else None
        )

        # --- TEKNİK PUAN (Max 50) ---
        teknik_puan = 0
        if ema50 and fiyat > ema50: teknik_puan += 6
        if ema200 and fiyat > ema200: teknik_puan += 6
        if ema10 and ema20 and ema50 and (ema10 > ema20 > ema50): teknik_puan += 6
        if minervini_uygun: teknik_puan += 8
        if tv_haftalik >= 0.1: teknik_puan += 6
        if adx is not None and adx > 20: teknik_puan += 4
        if macd_val is not None and macd_sig is not None and macd_val > macd_sig:
            teknik_puan += 4
        if rsi is not None:
            if 50 <= rsi <= 68: teknik_puan += 4
            elif rsi > 75: teknik_puan -= 6
        if hacim_orani >= 1.3 and gunluk_deg > 0: teknik_puan += 3
        if goreceli_guc > 0: teknik_puan += 3
        if uzamis: teknik_puan -= 10
        teknik_puan = max(0, min(50, teknik_puan))

        # --- TEMEL PUAN (Max 40) ---
        temel_puan = 0
        if fk is not None:
            if 0 < fk < 15: temel_puan += 6
            elif 15 <= fk < 25: temel_puan += 3
        if fd_favok is not None:
            if 0 < fd_favok < 10: temel_puan += 6
            elif 10 <= fd_favok < 15: temel_puan += 3
        if roe is not None:
            if roe > 25: temel_puan += 6
            elif roe > 15: temel_puan += 3
        if gelir_buyume is not None:
            if gelir_buyume > 30: temel_puan += 6
            elif gelir_buyume > 10: temel_puan += 3
        if borc_ozsermaye is not None:
            if 0 <= borc_ozsermaye < 0.8: temel_puan += 6
            elif 0.8 <= borc_ozsermaye < 1.5: temel_puan += 3
        if cari_oran is not None and cari_oran >= 1.2:
            temel_puan += 5
        if net_kar_marji is not None and net_kar_marji > 0:
            temel_puan += 5
        if lot_riskli:
            temel_puan -= 5
        temel_puan = max(0, min(40, temel_puan))

        def tv_etiket(r):
            if r >= 0.5: return "Güçlü Al"
            if r >= 0.1: return "Al"
            if r <= -0.5: return "Güçlü Sat"
            if r <= -0.1: return "Sat"
            return "Nötr"

        kayitlar.append({
            "Hisse": kod,
            "Sektor": sektor,
            "Fiyat": round(fiyat, 2),
            "Degisim": round(gunluk_deg, 2),
            "TV": tv_etiket(tv_rating),
            "TVHaftalik": tv_etiket(tv_haftalik),
            "OnPuan": max(0, min(90, teknik_puan + temel_puan)),
            "Teknik": teknik_puan,
            "Temel": temel_puan,
            "Minervini": minervini_uygun,
            "Uzamis": uzamis,
            "LotRiskli": lot_riskli,
            "BilancoYakin": bilanco_yakin,
            "HalkaAciklik": halka_aciklik,
            "DolasimLotM": dolasim_lot_m,
            "RSI": round(rsi, 1) if rsi is not None else "-",
            "GoreceliGuc": round(goreceli_guc, 1),
            "StopLoss": stop_loss,
            "Hedef2R": hedef_2r,
            "ZirveUzaklik": zirve_uzaklik,
            "EMA50Ustu": bool(ema50 and fiyat > ema50),
            "Grafik": f"https://tr.tradingview.com/chart/?symbol=BIST:{kod}",
        })

    # En güçlü ilk 3 sektör (en az 3 hissesi olan sektörler arasından ortalama yükselişe göre)
    sektor_ozet = []
    for sek, v in sektor_istatistik.items():
        if v["adet"] >= 3:
            ort_deg = round(v["deg_toplam"] / v["adet"], 2)
            hacim_mlr = round(v["hacim"] / 1_000_000_000, 2)
            sektor_ozet.append({"sektor": sek, "ort_deg": ort_deg, "hacim_mlr": hacim_mlr})
    sektor_ozet.sort(key=lambda x: (x["ort_deg"], x["hacim_mlr"]), reverse=True)

    return pd.DataFrame(kayitlar), rejim, portfoy_verileri, tum_fiyatlar, sektor_ozet[:3]


def haber_puanla(kod):
    if not GEMINI_API_KEY:
        return 0, ""
    sorgu = urllib.parse.quote(f"{kod} hisse OR KAP OR borsa")
    url = f"https://news.google.com/rss/search?q={sorgu}&hl=tr&gl=TR&ceid=TR:tr"
    feed = feedparser.parse(url)
    haberler = [f"- {e.title}" for e in feed.entries[:5]]
    if not haberler:
        return 0, ""
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        prompt = (
            f"{kod} hissesi hakkında son haberler:\n" + "\n".join(haberler) + "\n\n"
            "İlk satırda sadece -10 ile +10 arası etki puanı yaz (örnek: PUAN: 6). "
            "İkinci satırda tek cümleyle Türkçe özet yaz."
        )
        resp = client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt)
        satirlar = resp.text.strip().splitlines()
        puan = 0
        ozet = ""
        if satirlar and "PUAN:" in satirlar[0].upper():
            puan = max(-10, min(10, int(satirlar[0].split(":")[1].strip())))
            ozet = " ".join(satirlar[1:]).strip()
        return puan, ozet
    except Exception as e:
        print(f"Gemini hatası ({kod}): {e}")
        return 0, ""


def portfoy_kontrol(portfoy_verileri, hafiza, tr_saat):
    """Sabit %6 stop, İz Süren Stop (zirveden %7 geri çekilme) ve EMA20 kontrolü."""
    if not PORTFOY or not portfoy_verileri:
        return
    uyarilar = []
    uyarilan_set = set(hafiza.get("portfoy_uyarilari", []))
    zirveler = hafiza.setdefault("portfoy_zirveler", {})

    for kod, ayar in PORTFOY.items():
        if kod not in portfoy_verileri:
            continue
        v = portfoy_verileri[kod]
        fiyat = v["fiyat"]
        maliyet = ayar.get("maliyet") if isinstance(ayar, dict) else ayar
        adet = ayar.get("adet", 0) if isinstance(ayar, dict) else 0
        stop = (ayar.get("stop") if isinstance(ayar, dict) else None) or (
            round(maliyet * 0.94, 2) if maliyet else None
        )
        ema20 = v["ema20"]

        # Zirve fiyatını güncelle
        onceki_zirve = zirveler.get(kod, maliyet if maliyet else fiyat)
        yeni_zirve = max(onceki_zirve, fiyat)
        zirveler[kod] = round(yeni_zirve, 2)

        if kod in uyarilan_set:
            continue

        sebep = []
        if stop and fiyat <= stop:
            sebep.append(f"Otomatik %6 STOP ({stop} TL) kırıldı!")

        # İz Süren Stop: Maliyetten en az %7 kâra geçtikten sonra zirveden %7 düşerse
        if maliyet and yeni_zirve >= (maliyet * 1.07):
            iz_suren_stop = round(yeni_zirve * 0.93, 2)
            if fiyat <= iz_suren_stop:
                sebep.append(f"İz Süren Stop (Zirve {yeni_zirve} TL'den %7 düşüş: {iz_suren_stop} TL) tetiklendi!")

        if ema20 and fiyat < ema20:
            sebep.append(f"EMA20 ({ema20} TL) altına indi!")

        if sebep:
            kar_zarar = ""
            if maliyet:
                kz_yuzde = round(((fiyat - maliyet) / maliyet) * 100, 1)
                if adet > 0:
                    kz_tl = round((fiyat - maliyet) * adet, 2)
                    isaret = "+" if kz_tl >= 0 else ""
                    kar_zarar = f" | K/Z: %{kz_yuzde} ({isaret}{kz_tl} TL)"
                else:
                    kar_zarar = f" | K/Z: %{kz_yuzde}"
            uyarilar.append(
                f"🔴 <b>{kod}</b> — {fiyat} TL (%{v['degisim']}){kar_zarar}\n"
                f"• {' '.join(sebep)}\n"
                f"• <a href=\"{v['grafik']}\">Grafiği Aç</a>"
            )
            uyarilan_set.add(kod)

    if uyarilar:
        mesaj = f"🚨 <b>PORTFÖY SAT / KÂR KORUMA UYARISI</b> ({tr_saat})\n\n" + "\n\n".join(uyarilar)
        if telegram_gonder(mesaj):
            hafiza["portfoy_uyarilari"] = sorted(uyarilan_set)


def haftalik_karne_gonder(hafiza, tum_fiyatlar, tr_saat):
    """Cuma kapanışında hafta içi gönderilen tüm sinyallerin performansını denetler."""
    haftalik = hafiza["haftalik_takip"]
    sinyaller = haftalik.get("sinyaller", {})
    if not sinyaller:
        return

    sonuclar = []
    for kod, bilgi in sinyaller.items():
        giris = bilgi.get("giris_fiyat")
        guncel = tum_fiyatlar.get(kod)
        if giris and guncel and giris > 0:
            getiri = round(((guncel - giris) / giris) * 100, 2)
            sonuclar.append({
                "kod": kod,
                "giris": giris,
                "guncel": guncel,
                "getiri": getiri,
                "tarih": bilgi.get("tarih", ""),
            })

    if not sonuclar:
        return

    sonuclar.sort(key=lambda x: x["getiri"], reverse=True)
    toplam_adet = len(sonuclar)
    pozitif_adet = sum(1 for s in sonuclar if s["getiri"] > 0)
    basari_orani = round((pozitif_adet / toplam_adet) * 100, 1)
    ort_getiri = round(sum(s["getiri"] for s in sonuclar) / toplam_adet, 2)

    en_iyi = sonuclar[0]
    en_kotu = sonuclar[-1]

    satirlar = [
        f"📋 <b>HAFTALIK SİSTEM DENETİM KARNESİ</b> ({tr_saat})\n",
        f"• Toplam Sinyal: <b>{toplam_adet} Hisse</b>",
        f"• İsabet Oranı (Artıda Kalan): <b>%{basari_orani}</b> ({pozitif_adet}/{toplam_adet})",
        f"• Haftalık Ortalama Getiri: <b>%{ort_getiri}</b>\n",
        f"🥇 En İyi: <b>{en_iyi['kod']}</b> ({en_iyi['giris']} → {en_iyi['guncel']} TL | <b>%{en_iyi['getiri']}</b>)",
        f"🔻 En Kötü: <b>{en_kotu['kod']}</b> ({en_kotu['giris']} → {en_kotu['guncel']} TL | <b>%{en_kotu['getiri']}</b>)\n",
        "<b>Tüm Haftalık Sinyaller:</b>",
    ]

    for s in sonuclar[:15]:
        ikon = "🟢" if s["getiri"] >= 0 else "🔴"
        satirlar.append(f"{ikon} <b>{s['kod']}</b>: {s['giris']} → {s['guncel']} TL (%{s['getiri']})")

    if telegram_gonder("\n".join(satirlar)):
        haftalik["karne_gonderildi"] = True


def main():
    tr_simdi = datetime.now(timezone(timedelta(hours=3)))
    bugun = tr_simdi.strftime("%Y-%m-%d")
    hafta_id = tr_simdi.strftime("%Y-W%W")
    tr_saat = tr_simdi.strftime("%d.%m.%Y %H:%M")
    simdi_ts = tr_simdi.timestamp()

    hafiza = hafiza_yukle(bugun, hafta_id)
    gonderilen_set = set(hafiza["hisseler"])

    df, rejim, portfoy_verileri, tum_fiyatlar, top_sektorler = tradingview_bist_cek(simdi_ts)

    # 0) PORTFÖY STOP-LOSS & İZ SÜREN STOP KONTROLÜ
    portfoy_kontrol(portfoy_verileri, hafiza, tr_saat)

    if df.empty:
        print("Veri çekilemedi.")
        hafiza_kaydet(hafiza)
        return

    df = df.sort_values(by=["OnPuan", "GoreceliGuc"], ascending=False).head(TOP_N)
    tum_adaylar = []

    for row in df.to_dict("records"):
        h_puan, h_ozet = haber_puanla(row["Hisse"])
        row["Toplam"] = max(0, min(100, row["OnPuan"] + h_puan))
        row["HaberPuan"] = h_puan
        row["HaberOzet"] = h_ozet
        tum_adaylar.append(row)

    tum_adaylar.sort(key=lambda x: x["Toplam"], reverse=True)

    # 1) GÜN İÇİ ANLIK SİNYALLER
    puan_esigi = rejim["esik"]
    yeni_olumlular = [
        h for h in tum_adaylar
        if h["Toplam"] >= puan_esigi and h["EMA50Ustu"] and h["Hisse"] not in gonderilen_set
    ]

    if yeni_olumlular:
        satirlar = [
            f"🟢 <b>YENİ BIST OLUMLU SİNYAL</b> ({tr_saat})",
            f"{rejim['etiket']} | Eşik: {puan_esigi}+\n",
        ]
        for h in yeni_olumlular[:10]:
            etiketler = []
            if h["Minervini"]: etiketler.append("🔥 Minervini")
            if h["Uzamis"]: etiketler.append("⚠️ Uzamış")
            if h["LotRiskli"]: etiketler.append("⚠️ Sığ/Dağınık")
            if h["BilancoYakin"]: etiketler.append("⚠️ Bilanço Yakın")
            ek_etiket = f" | {' '.join(etiketler)}" if etiketler else ""
            zirve_txt = f" | Zirve: %{h['ZirveUzaklik']}" if h["ZirveUzaklik"] is not None else ""
            lot_txt = (
                f"\n• Halka Açıklık: <b>%{h['HalkaAciklik']}</b> ({h['DolasimLotM']}M Lot)"
                if h["HalkaAciklik"] is not None
                else ""
            )

            satir = (
                f"<b>{h['Hisse']}</b> ({h['Sektor']}) | {h['Fiyat']} TL (%{h['Degisim']}){ek_etiket}\n"
                f"• Puan: <b>{h['Toplam']}/100</b> (Tek:{h['Teknik']} Tem:{h['Temel']} Hab:{h['HaberPuan']})\n"
                f"• RSI: {h['RSI']} | Gün: {h['TV']} / Haf: {h['TVHaftalik']}{zirve_txt}{lot_txt}\n"
                f"• Stop (ATR): <b>{h['StopLoss']} TL</b> | 1. Hedef (2R): <b>{h['Hedef2R']} TL</b>\n"
                f"• <a href=\"{h['Grafik']}\">Grafiği Aç</a>"
            )
            if h["HaberOzet"]:
                satir += f"\n• <i>{h['HaberOzet']}</i>"
            satirlar.append(satir + "\n")

        if telegram_gonder("\n".join(satirlar)):
            haftalik_sinyaller = hafiza["haftalik_takip"]["sinyaller"]
            for h in yeni_olumlular[:10]:
                gonderilen_set.add(h["Hisse"])
                if h["Hisse"] not in haftalik_sinyaller:
                    haftalik_sinyaller[h["Hisse"]] = {
                        "giris_fiyat": h["Fiyat"],
                        "tarih": bugun,
                        "puan": h["Toplam"],
                    }
            hafiza["hisseler"] = sorted(gonderilen_set)
    else:
        print(f"[{tr_saat}] Yeni olumlu hisse yok (Eşik: {puan_esigi}).")

    # 2) GÜN SONU KAPANIŞ RAPORU (Saat 18:10 sonrası günde 1 kez)
    if tr_simdi.hour == 18 and tr_simdi.minute >= 10 and not hafiza["gun_sonu_gonderildi"]:
        ozet_satirlar = [
            f"📊 <b>BIST GÜN SONU KAPANIŞ ÖZETİ</b> ({tr_saat})",
            f"{rejim['etiket']}\n",
            f"Bugün toplam <b>{len(gonderilen_set)}</b> farklı hisse olumlu sinyal verdi.\n",
        ]

        if top_sektorler:
            ozet_satirlar.append("<b>🔥 Günün Öne Çıkan İlk 3 Sektörü:</b>")
            for s in top_sektorler:
                ozet_satirlar.append(f"• {s['sektor']}: Ort. <b>%{s['ort_deg']}</b> (Hacim: {s['hacim_mlr']} Mlr TL)")
            ozet_satirlar.append("")

        ozet_satirlar.append("<b>🏆 Günün En Yüksek Puanlı İlk 5 Hissesi:</b>\n")
        for i, h in enumerate(tum_adaylar[:5], 1):
            m_ikon = " 🔥" if h["Minervini"] else ""
            ozet_satirlar.append(
                f"{i}. <b>{h['Hisse']}</b>{m_ikon} ({h['Sektor']}) — {h['Fiyat']} TL (%{h['Degisim']}) | "
                f"Puan: <b>{h['Toplam']}</b> | Stop: {h['StopLoss']} | "
                f"<a href=\"{h['Grafik']}\">Grafik</a>"
            )

        if telegram_gonder("\n".join(ozet_satirlar)):
            hafiza["gun_sonu_gonderildi"] = True

    # 3) HAFTALIK SİSTEM DENETİM KARNESİ (Her Cuma 18:10 sonrası)
    if (
        tr_simdi.weekday() == 4
        and tr_simdi.hour == 18
        and tr_simdi.minute >= 10
        and not hafiza["haftalik_takip"]["karne_gonderildi"]
    ):
        haftalik_karne_gonder(hafiza, tum_fiyatlar, tr_saat)

    hafiza_kaydet(hafiza)


if __name__ == "__main__":
    main()
