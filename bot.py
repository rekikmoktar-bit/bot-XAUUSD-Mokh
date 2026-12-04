"""
Bot d'alertes Confluence Pro — XAUUSD (1m, 5m, 15m) → Telegram
---------------------------------------------------------------
Reprend les règles de l'indicateur TradingView « Confluence Pro » et envoie sur Telegram :
  • chaque signal ACHAT / VENTE (entrée, SL, TP1, TP2, TP3, distances en $, risque, taille)
  • TP1 / TP2 / TP3 touchés, SL touché, sortie à break-even
  • le bilan de la semaine (R gagnés / R perdus) le vendredi après la clôture de l'or

Données : contrat perpétuel XAUUSDT de Binance (temps réel, gratuit, sans clé).
          Secours : Yahoo GC=F (contrat à terme COMEX, cotations retardées).

Utilisation :
  python bot.py            -> une vérification puis s'arrête
  python bot.py --loop     -> tourne en continu, vérifie chaque minute (nécessaire pour le 1m)
  python bot.py --bilan    -> envoie tout de suite le bilan de la semaine en cours

Secrets (variables d'environnement) : TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
Sans eux, les messages sont seulement affichés (mode test).

Ce n'est pas un conseil financier. Testez avant de risquer de l'argent réel.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta

import numpy as np
import pandas as pd

# Utiliser les certificats de l'ordinateur (trousseau macOS) — évite CERTIFICATE_VERIFY_FAILED
try:
    import truststore

    truststore.inject_into_ssl()
except Exception:  # noqa: BLE001
    try:
        import ssl

        import certifi

        ssl._create_default_https_context = lambda: ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "config.json")
STATE_FILE = os.path.join(HERE, "state.json")
NY = "America/New_York"
PARIS = "Europe/Paris"

# unité de temps -> (intervalle Binance, intervalle Yahoo, période Yahoo, durée d'une bougie)
TIMEFRAMES = {
    "1m": ("1m", "1m", "7d", timedelta(minutes=1)),
    "5m": ("5m", "5m", "60d", timedelta(minutes=5)),
    "15m": ("15m", "15m", "60d", timedelta(minutes=15)),
    "30m": ("30m", "30m", "60d", timedelta(minutes=30)),
    "1h": ("1h", "60m", "365d", timedelta(hours=1)),
}
# unité de temps supérieure pour le filtre de tendance (comme le mode Auto de l'indicateur)
HTF = {"1m": "15min", "5m": "30min", "15m": "1h", "30m": "4h", "1h": "4h"}


# ───────────────────────────── indicators (TradingView formulas) ─────────────────────────────
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rma(s, n):
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def true_range(df):
    prev_close = df["Close"].shift(1)
    return pd.concat(
        [df["High"] - df["Low"], (df["High"] - prev_close).abs(), (df["Low"] - prev_close).abs()], axis=1
    ).max(axis=1)


def rsi(close, n):
    ch = close.diff()
    up = rma(ch.clip(lower=0), n)
    dn = rma((-ch).clip(lower=0), n)
    rs = up / dn.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(100)


def dmi(df, n):
    up = df["High"].diff()
    dn = -df["Low"].diff()
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = rma(true_range(df), n)
    di_p = 100 * rma(pd.Series(plus_dm, index=df.index), n) / tr
    di_m = 100 * rma(pd.Series(minus_dm, index=df.index), n) / tr
    dx = 100 * (di_p - di_m).abs() / (di_p + di_m).replace(0, np.nan)
    return di_p, di_m, rma(dx.fillna(0), n)


def bars_since(cond):
    idx = np.arange(len(cond), dtype=float)
    last = pd.Series(np.where(cond.values, idx, np.nan), index=cond.index).ffill()
    return pd.Series(idx, index=cond.index) - last  # NaN if never happened


def compute(df, cfg, htf_rule):
    c, h, l, o = df["Close"], df["High"], df["Low"], df["Open"]
    x = pd.DataFrame(index=df.index)
    x["emaF"] = ema(c, cfg["ema_fast"])
    x["emaM"] = ema(c, cfg["ema_mid"])
    x["emaS"] = ema(c, cfg["ema_slow"])
    x["atr"] = rma(true_range(df), cfg["atr_length"])
    x["rsi"] = rsi(c, cfg["rsi_length"])
    di_p, di_m, adx = dmi(df, cfg["adx_length"])
    x["diP"], x["diM"], x["adx"] = di_p, di_m, adx

    vol = df["Volume"].fillna(0)
    vol_sma = vol.rolling(cfg["volume_length"]).mean()
    has_vol = vol_sma > 0
    x["c5"] = (~has_vol) | (vol > vol_sma)

    # Higher timeframe: previous COMPLETED higher-timeframe candle (no repaint)
    htf_close = c.resample(htf_rule, label="left", closed="left").last().dropna()
    htf_ema = ema(htf_close, cfg["htf_ema_length"])
    x["htfC"] = htf_close.shift(1).reindex(df.index, method="ffill")
    x["htfE"] = htf_ema.shift(1).reindex(df.index, method="ffill")

    x["c1L"] = x["htfC"] > x["htfE"]
    x["c1S"] = x["htfC"] < x["htfE"]
    x["c2L"] = (x["emaM"] > x["emaS"]) & (c > x["emaM"])
    x["c2S"] = (x["emaM"] < x["emaS"]) & (c < x["emaM"])
    x["c3L"] = (x["adx"] >= cfg["adx_min"]) & (x["diP"] > x["diM"])
    x["c3S"] = (x["adx"] >= cfg["adx_min"]) & (x["diM"] > x["diP"])
    x["c4L"] = x["rsi"] > 50
    x["c4S"] = x["rsi"] < 50
    x["scoreL"] = x[["c1L", "c2L", "c3L", "c4L", "c5"]].sum(axis=1)
    x["scoreS"] = x[["c1S", "c2S", "c3S", "c4S", "c5"]].sum(axis=1)

    pb = cfg["pullback_lookback"]
    touch_l = bars_since(l <= x["emaF"]) <= pb
    touch_s = bars_since(h >= x["emaF"]) <= pb
    x["pbL"] = touch_l & (c > x["emaF"]) & (c > h.shift(1)) & (c > o)
    x["pbS"] = touch_s & (c < x["emaF"]) & (c < l.shift(1)) & (c < o)
    don_hi = h.rolling(cfg["donchian_length"]).max().shift(1)
    don_lo = l.rolling(cfg["donchian_length"]).min().shift(1)
    x["boL"] = c > don_hi
    x["boS"] = c < don_lo

    mode = cfg["entry_mode"]
    use_pb = mode in ("both", "pullback")
    use_bo = mode in ("both", "breakout")
    trig_l = (x["pbL"] & use_pb) | (x["boL"] & use_bo)
    trig_s = (x["pbS"] & use_pb) | (x["boS"] & use_bo)
    allow_l = cfg["direction"] in ("both", "long")
    allow_s = cfg["direction"] in ("both", "short")
    x["longSetup"] = allow_l & trig_l & (x["scoreL"] >= cfg["min_score"])
    x["shortSetup"] = allow_s & trig_s & (x["scoreS"] >= cfg["min_score"])

    x["structL"] = l.rolling(cfg["sl_lookback"]).min() - cfg["sl_buffer_atr"] * x["atr"]
    x["structS"] = h.rolling(cfg["sl_lookback"]).max() + cfg["sl_buffer_atr"] * x["atr"]
    return x


# ───────────────────────────── trade simulation (same rules as the indicator) ─────────────────────────────
def simulate(df, x, cfg):
    """Replays the strategy bar by bar. Returns (events, open_trade)."""
    p1f = cfg["tp1_percent"] / 100.0
    p2f = min(cfg["tp2_percent"], 100 - cfg["tp1_percent"]) / 100.0
    p3f = max(0.0, 1.0 - p1f - p2f)
    has_tp3 = p3f > 1e-4
    tp1r, tp2r, tp3r = cfg["tp1_r"], cfg["tp2_r"], cfg["tp3_r"]

    events, t = [], None
    day, day_r, day_locked = None, 0.0, False
    warmup = max(cfg["ema_slow"], cfg["donchian_length"], 50)

    H, L, C = df["High"].values, df["Low"].values, df["Close"].values
    times = df.index

    for i in range(warmup, len(df)):
        ts = times[i]
        d = ts.tz_convert("UTC").date() if ts.tzinfo else ts.date()
        if d != day:
            day, day_r, day_locked = d, 0.0, False

        # 1) manage the open trade
        if t is not None:
            lng = t["dir"] == 1
            hit = lambda lvl: H[i] >= lvl if lng else L[i] <= lvl
            stop_hit = L[i] <= t["stop"] if lng else H[i] >= t["stop"]
            closed, new_stop = False, None
            if stop_hit:
                t["realized"] += t["remaining"] * t["stop_r"]
                t["remaining"] = 0.0
                closed = True
                kind = "stop" if not t["hit1"] else ("be" if t["stop_r"] == 0 else "trail")
            else:
                if not t["hit1"] and hit(t["tp1"]):
                    t["hit1"] = True
                    t["realized"] += p1f * tp1r
                    t["remaining"] -= p1f
                    if cfg["breakeven_after_tp1"]:
                        new_stop = (t["entry"], 0.0)
                    events.append(dict(time=ts, type="tp1", trade=dict(t), new_stop=new_stop))
                if t["hit1"] and not t["hit2"] and hit(t["tp2"]):
                    t["hit2"] = True
                    t["realized"] += p2f * tp2r
                    t["remaining"] -= p2f
                    ns = (t["tp1"], tp1r) if cfg["trail_to_tp1_after_tp2"] else None
                    if not has_tp3 or t["remaining"] <= 1e-4:
                        t["remaining"] = 0.0
                        closed, kind = True, "tp2"
                    else:
                        new_stop = ns or new_stop
                        events.append(dict(time=ts, type="tp2", trade=dict(t), new_stop=ns))
                if has_tp3 and t["hit2"] and not closed and hit(t["tp3"]):
                    t["realized"] += t["remaining"] * tp3r
                    t["remaining"] = 0.0
                    closed, kind = True, "tp3"
                if not closed and new_stop is not None:
                    t["stop"], t["stop_r"] = new_stop
            if closed:
                day_r += t["realized"]
                events.append(dict(time=ts, type="exit", kind=kind, trade=dict(t)))
                t = None
                if cfg["daily_stop"] and not day_locked and day_r <= -cfg["daily_stop_r"]:
                    day_locked = True
                    events.append(dict(time=ts, type="daystop", day_r=day_r))

        # 2) new signal (one trade at a time)
        if t is None and not (cfg["daily_stop"] and day_locked):
            row = x.iloc[i]
            sig = 1 if row["longSetup"] else (-1 if row["shortSetup"] else 0)
            if sig != 0 and not np.isnan(row["atr"]):
                atr = row["atr"]
                sl = row["structL"] if sig == 1 else row["structS"]
                if abs(C[i] - sl) > cfg["max_sl_atr"] * atr:
                    sl = C[i] - sig * cfg["atr_stop"] * atr
                if abs(C[i] - sl) < 0.5 * atr:
                    sl = C[i] - sig * 0.5 * atr
                risk = abs(C[i] - sl)
                if risk > 0:
                    lng = sig == 1
                    t = dict(
                        dir=sig, entry=C[i], stop=sl, sl0=sl, risk=risk,
                        tp1=C[i] + sig * tp1r * risk, tp2=C[i] + sig * tp2r * risk,
                        tp3=C[i] + sig * tp3r * risk,
                        hit1=False, hit2=False, remaining=1.0, realized=0.0, stop_r=-1.0,
                        score=int(row["scoreL"] if lng else row["scoreS"]),
                        trigger=("Pullback" if (row["pbL"] if lng else row["pbS"]) else "Breakout"),
                        checks=[bool(row[k + ("L" if lng else "S")]) for k in ("c1", "c2", "c3", "c4")] + [bool(row["c5"])],
                        has_tp3=has_tp3, opened=ts,
                    )
                    events.append(dict(time=ts, type="entry", trade=dict(t)))
    return events, t




# ───────────────────────────── sending ─────────────────────────────
def send(text):
    token = (os.getenv("TELEGRAM_TOKEN") or "").strip()
    chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not (token and chat):
        print("----- (mode test : TELEGRAM_TOKEN / TELEGRAM_CHAT_ID non définis) -----\n" + text + "\n")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    # 1er essai avec mise en forme ; si Telegram la refuse, renvoi en texte simple
    for payload in ({"chat_id": chat, "text": text, "parse_mode": "Markdown"},
                    {"chat_id": chat, "text": text.replace("*", "")}):
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, data=urllib.parse.urlencode(payload).encode())
                with urllib.request.urlopen(req, timeout=30) as r:
                    if r.status == 200:
                        print("Telegram : envoyé")
                        time.sleep(1)
                        return
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="ignore")
                print(f"Telegram : erreur {e.code} {body}")
                if e.code == 401:
                    sys.exit("TELEGRAM_TOKEN incorrect : recopie-le depuis @BotFather.")
                if e.code == 400 and "chat not found" in body:
                    sys.exit("TELEGRAM_CHAT_ID incorrect, ou tu n'as jamais écrit à ton bot.")
                break  # 400 formatting error -> try plain text
            except Exception as e:  # noqa: BLE001
                print(f"Telegram : erreur {e}")
                time.sleep(5)
    print("Telegram : message NON envoyé")




# ───────────────────────────── messages (en français) ─────────────────────────────
def px(p):
    return f"{p:,.2f}".replace(",", " ")


def usd(d):
    return f"{d:+,.2f} $".replace(",", " ")


def rtxt(r):
    return f"{r:+.2f}R"


def hhmm(ts):
    return ts.tz_convert(PARIS).strftime("%d/%m %H:%M")


def format_event(ev, tf, cfg, source):
    t = ev.get("trade", {})
    sym = cfg.get("symbol_name", "XAUUSD")
    name = f"{sym} {tf}"
    if ev["type"] == "entry":
        lng = t["dir"] == 1
        risk_usd = cfg["account_size"] * cfg["risk_percent"] / 100
        oz = risk_usd / t["risk"]
        labels = ["Tendance UT sup.", "EMA 50/200", "ADX", "RSI", "Volume"]
        checks = " ".join(("✅" if ok else "❌") + lab for ok, lab in zip(t["checks"], labels))
        e = t["entry"]
        lines = [
            f"{'🟢 *ACHAT*' if lng else '🔴 *VENTE*'} {name} — score {t['score']}/5",
            f"Signal : {'Pullback' if t['trigger'] == 'Pullback' else 'Cassure'} · bougie clôturée {hhmm(ev['time'])}",
            f"Entrée : {px(e)}",
            f"SL : {px(t['sl0'])}  ({usd(t['sl0'] - e)} · -1R)",
            f"TP1 : {px(t['tp1'])}  ({usd(t['tp1'] - e)} · +{cfg['tp1_r']:g}R · fermer {cfg['tp1_percent']} %)",
            f"TP2 : {px(t['tp2'])}  ({usd(t['tp2'] - e)} · +{cfg['tp2_r']:g}R · fermer {cfg['tp2_percent']} %)",
        ]
        if t["has_tp3"]:
            lines.append(f"TP3 : {px(t['tp3'])}  ({usd(t['tp3'] - e)} · +{cfg['tp3_r']:g}R · fermer le reste)")
        if abs(t["stop"] - t["sl0"]) > 1e-9:
            lines.append(f"➡️ SL actuel (déjà déplacé) : {px(t['stop'])}")
        lots = oz / 100
        lot_txt = f"{lots:.2f} lot" if lots >= 0.01 else "< 0.01 lot : vérifie le minimum de ton broker"
        lines += [
            f"Risque : {risk_usd:.2f} $ ({cfg['risk_percent']:g} %) · Taille : {oz:.2f} oz ({lot_txt})",
            checks,
            f"Source : {source}",
        ]
        return "\n".join(lines)

    side = "ACHAT" if t.get("dir") == 1 else "VENTE"
    ref = f"{side} {name} ouvert {hhmm(t['opened'])}" if t.get("opened") is not None else name
    if ev["type"] in ("tp1", "tp2"):
        n = ev["type"][-1]
        msg = f"✅ *TP{n} touché* à {px(t['tp' + n])} — {ref}\n{hhmm(ev['time'])}"
        if ev.get("new_stop"):
            where = "break-even = prix d'entrée" if n == "1" else "niveau du TP1"
            msg += f"\n➡️ Déplace ton SL à {px(ev['new_stop'][0])} ({where})"
        return msg
    if ev["type"] == "exit":
        head = {
            "stop": f"❌ *SL touché* à {px(t['stop'])}",
            "be": f"🔒 *SL à break-even touché* à {px(t['stop'])}",
            "trail": f"🔒 *SL (niveau TP1) touché* à {px(t['stop'])}",
            "tp2": f"🏆 *TP2 touché* à {px(t['tp2'])} — trade clôturé",
            "tp3": f"🏆 *TP3 touché* à {px(t['tp3'])} — trade clôturé",
        }[ev["kind"]]
        return f"{head}\n{ref}\nRésultat : *{rtxt(t['realized'])}*"
    if ev["type"] == "daystop":
        return f"⛔ {name} : stop journalier atteint ({rtxt(ev['day_r'])}). Plus de trades aujourd'hui sur cette unité de temps."
    return ""


# ───────────────────────────── données ─────────────────────────────
def fetch_binance(tf):
    interval = TIMEFRAMES[tf][0]
    url = f"https://fapi.binance.com/fapi/v1/klines?symbol=XAUUSDT&interval={interval}&limit=1500"
    with urllib.request.urlopen(url, timeout=30) as r:
        rows = json.loads(r.read().decode())
    df = pd.DataFrame(rows).iloc[:, :6]
    df.columns = ["t", "Open", "High", "Low", "Close", "Volume"]
    df.index = pd.to_datetime(df.pop("t").astype("int64"), unit="ms", utc=True)
    return df.astype(float)


def fetch_yahoo(tf):
    import yfinance as yf

    _, interval, period, _ = TIMEFRAMES[tf]
    df = yf.Ticker("GC=F").history(period=period, interval=interval, auto_adjust=False)
    if df is None or df.empty:
        raise RuntimeError("Yahoo : aucune donnée")
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
    df.index = df.index.tz_convert("UTC")
    return df


KRAKEN_INTERVAL = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}


def fetch_kraken(tf):
    """PAXG/USD sur Kraken : or tokenisé (1 PAXG = 1 once), temps réel, accessible depuis les serveurs GitHub."""
    url = f"https://api.kraken.com/0/public/OHLC?pair=PAXGUSD&interval={KRAKEN_INTERVAL[tf]}"
    with urllib.request.urlopen(url, timeout=30) as r:
        data = json.loads(r.read().decode())
    if data.get("error"):
        raise RuntimeError(f"Kraken : {data['error']}")
    key = next(k for k in data["result"] if k != "last")
    df = pd.DataFrame(data["result"][key]).iloc[:, [0, 1, 2, 3, 4, 6]]
    df.columns = ["t", "Open", "High", "Low", "Close", "Volume"]
    df.index = pd.to_datetime(df.pop("t").astype("int64"), unit="s", utc=True)
    return df.astype(float)


def fetch(tf, cfg):
    pref = cfg.get("data_source", "auto")
    order = ["binance", "kraken", "yahoo"]
    if pref in order:
        order = [pref] + [s for s in order if s != pref]
    last_err = None
    for src in order:
        try:
            if src == "binance":
                return fetch_binance(tf), "Binance XAUUSDT (temps réel)"
            if src == "kraken":
                return fetch_kraken(tf), "Kraken PAXG/USD (temps réel)"
            return fetch_yahoo(tf), "Yahoo GC=F (retardé)"
        except Exception as e:  # noqa: BLE001
            print(f"{tf} : source {src} indisponible ({e})")
            last_err = e
    raise RuntimeError(f"aucune source de données ({last_err})")


def spot_open_mask(idx):
    """Heures d'ouverture de l'or au comptant : dim. 18:00 → ven. 17:00 (New York), pause 17:00-18:00 chaque jour."""
    ny = idx.tz_convert(NY)
    wd, h = ny.dayofweek, ny.hour
    closed = (wd == 5) | ((wd == 4) & (h >= 17)) | ((wd == 6) & (h < 18)) | ((wd <= 3) & (h == 17))
    return ~np.asarray(closed)


def prepare(df, tf):
    now = pd.Timestamp.now(tz="UTC")
    df = df[(df.index + TIMEFRAMES[tf][3]) <= now]  # seulement les bougies clôturées
    return df[spot_open_mask(df.index)]  # comme le graphique XAUUSD de ton broker


# ───────────────────────────── bilan de la semaine ─────────────────────────────
def week_id(ts):
    t = ts.tz_convert(NY) + pd.Timedelta(hours=6)  # la séance du dimanche soir compte pour la semaine suivante
    y, w, _ = t.isocalendar()
    return f"{y}-S{w:02d}"


def weekly_report(state, cfg, week):
    trades = [j for j in state.get("journal", []) if j["week"] == week]
    risk_usd = cfg["account_size"] * cfg["risk_percent"] / 100
    lines = [f"📊 *Bilan de la semaine {week}* — {cfg.get('symbol_name', 'XAUUSD')}"]
    if not trades:
        lines.append("Aucun trade clôturé cette semaine.")
        return "\n".join(lines)
    best = None
    for tf in cfg["timeframes"]:
        tt = [j for j in trades if j["tf"] == tf]
        if not tt:
            lines.append(f"\n*{tf}* : aucun trade")
            continue
        g = [j["r"] for j in tt if j["r"] > 1e-4]
        p = [j["r"] for j in tt if j["r"] < -1e-4]
        be = len(tt) - len(g) - len(p)
        net = sum(j["r"] for j in tt)
        best = (tf, net) if best is None or net > best[1] else best
        lines.append(
            f"\n*{tf}* : {len(tt)} trades ({len(g)} G / {len(p)} P / {be} BE)\n"
            f"   R gagnés {sum(g):+.2f} · R perdus {sum(p):.2f} · net *{net:+.2f}R*"
        )
    g_all = sum(j["r"] for j in trades if j["r"] > 1e-4)
    p_all = sum(j["r"] for j in trades if j["r"] < -1e-4)
    n_win = sum(1 for j in trades if j["r"] > 1e-4)
    net_all = g_all + p_all
    lines += [
        "\n━━━━━━━━━━",
        f"*Total* : {len(trades)} trades · réussite {n_win / len(trades) * 100:.0f} %",
        f"R gagnés : *{g_all:+.2f}R*",
        f"R perdus : *{p_all:.2f}R*",
        f"Net : *{net_all:+.2f}R*  ≈ {net_all * risk_usd:+.2f} $ (à {risk_usd:.0f} $ de risque/trade)",
    ]
    if best is not None:
        lines.append(f"Meilleure unité de temps : {best[0]} ({best[1]:+.2f}R)")
    return "\n".join(lines)


def maybe_weekly_report(state, cfg, force=False):
    now = pd.Timestamp.now(tz="UTC")
    ny = now.tz_convert(NY)
    after_close = (ny.dayofweek == 4 and ny.hour >= 17) or ny.dayofweek == 5 or (ny.dayofweek == 6 and ny.hour < 18)
    week = week_id(now)
    if force or (cfg.get("weekly_report", True) and after_close and state.get("last_report") != week):
        send(weekly_report(state, cfg, week))
        if not force:
            state["last_report"] = week


# ───────────────────────────── boucle principale ─────────────────────────────
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            s = json.load(open(STATE_FILE))
            if isinstance(s, dict) and "last" in s:
                return s
        except Exception:  # noqa: BLE001
            pass
    return {"last": {}, "journal": [], "last_report": None}


def save_state(state):
    cutoff = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=90)).isoformat()
    state["journal"] = [j for j in state["journal"] if j["t"] >= cutoff]
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1)


def run_once(cfg, state):
    if not state["last"]:
        send(
            f"🤖 Bot {cfg.get('symbol_name', 'XAUUSD')} démarré — unités de temps : {', '.join(cfg['timeframes'])}.\n"
            "Tu recevras chaque signal, chaque TP/SL touché et le bilan du vendredi soir."
        )
    for tf in cfg["timeframes"]:
        if tf not in TIMEFRAMES:
            print(f"{tf} : unité de temps non gérée ({list(TIMEFRAMES)})")
            continue
        try:
            raw, source = fetch(tf, cfg)
            df = prepare(raw, tf)
            if len(df) < cfg["ema_slow"] + 50:
                print(f"{tf} : pas assez d'historique ({len(df)} bougies)")
                continue
            x = compute(df, cfg, HTF[tf])
            events, open_trade = simulate(df, x, cfg)
        except Exception as e:  # noqa: BLE001
            print(f"{tf} : ignoré ({e})")
            continue

        last_bar = df.index[-1]
        prev = state["last"].get(tf)
        if prev is None:
            if open_trade is not None:  # premier passage : on ne renvoie pas l'historique
                ev = dict(time=open_trade["opened"], type="entry", trade=open_trade)
                send("(trade déjà en cours)\n" + format_event(ev, tf, cfg, source))
        else:
            for e in [e for e in events if e["time"] > pd.Timestamp(prev)][-10:]:
                send(format_event(e, tf, cfg, source))
                if e["type"] == "exit":
                    tr = e["trade"]
                    state["journal"].append(
                        dict(t=e["time"].isoformat(), week=week_id(e["time"]), tf=tf, dir=tr["dir"],
                             r=round(tr["realized"], 4), kind=e["kind"])
                    )
        state["last"][tf] = last_bar.isoformat()
        print(f"{tf} : ok · dernière bougie {hhmm(last_bar)} · {source}"
              + (f" · trade en cours ({'ACHAT' if open_trade['dir'] == 1 else 'VENTE'})" if open_trade else ""))
    maybe_weekly_report(state, cfg)
    save_state(state)


def main():
    args = set(sys.argv[1:])
    state = load_state()
    if "--bilan" in args:
        maybe_weekly_report(state, json.load(open(CONFIG_FILE)), force=True)
        return
    if "--loop" not in args:
        run_once(json.load(open(CONFIG_FILE)), state)
        return
    print("Mode continu : vérification chaque minute. Ctrl + C pour arrêter.")
    while True:
        try:
            run_once(json.load(open(CONFIG_FILE)), state)  # config relue à chaque tour
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"Erreur (on continue) : {e}")
        now = time.time()
        time.sleep(60 - (now % 60) + 3)  # 3 s après la clôture de chaque minute


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nBot arrêté.")
