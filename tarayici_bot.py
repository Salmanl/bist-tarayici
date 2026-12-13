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

MIN_HACIM_MILYON = 10
TOP_N = 15
HAFIZA_DOSYASI = "gonderilenler.json"


def hafiza_yukle(bugun):
    if os.path.exists(HAFIZA_DOSYASI):
        try:
            with open(HAFIZA_DOSYASI, "r", encoding="utf-8") as f:
                veri = json.load(f)
            if veri.get("tarih") == bugun:
                return veri
        except Exception:
            pass
    return {"tarih": bugun, "hisseler": [], "gun_sonu_gonderildi": False}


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


def tradingview_bist_cek():
    url = "https://scanner.tradingview.com/turkey/scan"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Content-Type": "application/json",
    }

    xu100_perf_1m = 0.0
    try:
        xu_payload = {
            "symbols": {"tickers": ["BIST:XU100"], "query": {"types": []}},
            "columns": ["Perf.1M"],
        }
        xu_resp = requests.post(url, json=xu_payload, headers=headers, timeout=15)
        if xu_resp.status_code == 200:
            xu_data = xu_resp.json().get("data", [])
            if xu_data and xu_data[0]["d"][0] is not None:
                xu100_perf_1m = float(xu_data[0]["d"][0])
    except Exception:
        pass

    columns = [
        "name", "close", "change", "volume", "average_volume_30d_calc",
        "Value.Traded", "EMA10", "EMA20", "EMA50", "EMA200", "RSI",
        "Perf.1M", "Recommend.All", "price_earnings_ttm",
        "enterprise_value_ebitda_ttm", "return_on_equity",
        "total_revenue_yoy_growth_ttm",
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

        if tl_hacim < (MIN_HACIM_MILYON * 1_000_000):
            continue

        ema10, ema20, ema50, ema200 = d[6], d[7], d[8], d[9]
        rsi = float(d[10]) if d[10] is not None else None
        perf_1m = float(d[11]) if d[11] is not None else 0.0
        tv_rating = float(d[12]) if d[12] is not None else 0.0
        fk = float(d[13]) if d[13] is not None else None
        fd_favok = float(d[14]) if d[14] is not None else None
        roe = float(d[15]) if d[15] is not None else None
        gelir_buyume = float(d[16]) if d[16] is not None else None

        hacim_orani = (hacim / ort_hacim_30) if ort_hacim_30 > 0 else 1.0
        goreceli_guc = perf_1m - xu100_perf_1m

        teknik_puan = 0
        if ema50 and fiyat > ema50: teknik_puan += 10
        if ema200 and fiyat > ema200: teknik_puan += 10
        if ema10 and ema20 and ema50 and (ema10 > ema20 > ema50): teknik_puan += 10
        if rsi is not None:
            if 50 <= rsi <= 70: teknik_puan += 10
            elif rsi > 75: teknik_puan -= 5
        if hacim_orani >= 1.3 and gunluk_deg > 0: teknik_puan += 5
        if goreceli_guc > 0: teknik_puan += 5

        temel_puan = 0
        if fk is not None:
            if 0 < fk < 15: temel_puan += 10
            elif 15 <= fk < 25: temel_puan += 5
        if fd_favok is not None:
            if 0 < fd_favok < 10: temel_puan += 10
            elif 10 <= fd_favok < 15: temel_puan += 5
        if roe is not None:
            if roe > 25: temel_puan += 10
            elif roe > 15: temel_puan += 5
        if gelir_buyume is not None:
            if gelir_buyume > 30: temel_puan += 10
            elif gelir_buyume > 10: temel_puan += 5

        tv_sinyal = "Nötr"
        if tv_rating >= 0.5: tv_sinyal = "Güçlü Al"
        elif tv_rating >= 0.1: tv_sinyal = "Al"
        elif tv_rating <= -0.5: tv_sinyal = "Güçlü Sat"
        elif tv_rating <= -0.1: tv_sinyal = "Sat"

        kayitlar.append({
            "Hisse": kod,
            "Fiyat": round(fiyat, 2),
            "Degisim": round(gunluk_deg, 2),
            "TV": tv_sinyal,
            "OnPuan": max(0, min(90, teknik_puan + temel_puan)),
            "Teknik": teknik_puan,
            "Temel": temel_puan,
            "RSI": round(rsi, 1) if rsi is not None else "-",
            "GoreceliGuc": round(goreceli_guc, 1),
            "StopLoss": round(fiyat * 0.94, 2),
            "EMA50Ustu": bool(ema50 and fiyat > ema50),
            "Grafik": f"https://tr.tradingview.com/chart/?symbol=BIST:{kod}",
        })

    return pd.DataFrame(kayitlar)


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
        resp = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        satirlar = resp.text.strip().splitlines()
        puan = 0
        ozet = ""
        if satirlar and "PUAN:" in satirlar[0].upper():
            puan = max(-10, min(10, int(satirlar[0].split(":")[1].strip())))
            ozet = " ".join(satirlar[1:]).strip()
        return puan, ozet
    except Exception:
        return 0, ""


def main():
    tr_simdi = datetime.now(timezone(timedelta(hours=3)))
    bugun = tr_simdi.strftime("%Y-%m-%d")
    tr_saat = tr_simdi.strftime("%d.%m.%Y %H:%M")

    hafiza = hafiza_yukle(bugun)
    gonderilen_set = set(hafiza["hisseler"])

    df = tradingview_bist_cek()
    if df.empty:
        print("Veri çekilemedi.")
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

    # 1) GÜN İÇİ ANLIK SİNYALLER (Sadece bugün daha önce gönderilmemiş olumlular)
    yeni_olumlular = [
        h for h in tum_adaylar
        if h["Toplam"] >= 65 and h["EMA50Ustu"] and h["Hisse"] not in gonderilen_set
    ]

    if yeni_olumlular:
        satirlar = [f"🟢 <b>YENİ BIST OLUMLU SİNYAL</b> ({tr_saat})\n"]
        for h in yeni_olumlular[:10]:
            satir = (
                f"<b>{h['Hisse']}</b> | {h['Fiyat']} TL (%{h['Degisim']})\n"
                f"• Puan: <b>{h['Toplam']}/100</b> (Tek:{h['Teknik']} Tem:{h['Temel']} Hab:{h['HaberPuan']})\n"
                f"• RSI: {h['RSI']} | TV: {h['TV']} | Stop: {h['StopLoss']} TL\n"
                f"• <a href=\"{h['Grafik']}\">Grafiği Aç</a>"
            )
            if h["HaberOzet"]:
                satir += f"\n• <i>{h['HaberOzet']}</i>"
            satirlar.append(satir + "\n")

        if telegram_gonder("\n".join(satirlar)):
            for h in yeni_olumlular[:10]:
                gonderilen_set.add(h["Hisse"])
            hafiza["hisseler"] = sorted(gonderilen_set)
    else:
        print(f"[{tr_saat}] Yeni olumlu hisse yok (öncekiler zaten gönderildi).")

    # 2) GÜN SONU KAPANIŞ RAPORU (Saat 18:10 sonrası günde 1 kez)
    if tr_simdi.hour == 18 and tr_simdi.minute >= 10 and not hafiza["gun_sonu_gonderildi"]:
        ozet_satirlar = [
            f"📊 <b>BIST GÜN SONU KAPANIŞ ÖZETİ</b> ({tr_saat})\n",
            f"Bugün toplam <b>{len(gonderilen_set)}</b> farklı hisse olumlu sinyal verdi.\n",
            "<b>🏆 Günün En Yüksek Puanlı İlk 5 Hissesi:</b>\n",
        ]
        for i, h in enumerate(tum_adaylar[:5], 1):
            ozet_satirlar.append(
                f"{i}. <b>{h['Hisse']}</b> — {h['Fiyat']} TL (%{h['Degisim']}) | "
                f"Puan: <b>{h['Toplam']}</b> | TV: {h['TV']} | "
                f"<a href=\"{h['Grafik']}\">Grafik</a>"
            )

        if telegram_gonder("\n".join(ozet_satirlar)):
            hafiza["gun_sonu_gonderildi"] = True

    hafiza_kaydet(hafiza)


if __name__ == "__main__":
    main()
