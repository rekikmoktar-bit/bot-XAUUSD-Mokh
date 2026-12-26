"""
Bot d'alertes Confluence Pro — XAUUSD → Telegram, avec analyse de Claude avant chaque signal
-------------------------------------------------------------------------------------------
1. L'indicateur « Confluence Pro » détecte un trade possible (entrée, SL, TP1/TP2/TP3).
2. Le bot prépare le contexte : graphique, plus haut/bas d'hier, range Asie, sommets/creux,
   chiffres ronds, tendances 15m/1h, volatilité, session, annonces économiques USD.
3. Claude (API Anthropic) analyse le tout selon les principes des grands traders
   et lui donne une note de qualité sur 10 (9-10 à prendre, 8 presque valide, 7 risqué).
4. Seuls les trades validés t'arrivent sur Telegram (graphique + analyse), puis le suivi
   TP1 / TP2 / TP3 / SL, et le bilan de la semaine le vendredi soir.

Ajouts v2 (adaptés à l'or depuis le pack « Day Trader skill », MIT, Jake Schincariol) :
  • Time Machine : avant l'envoi, le trade est rejoué 10 000 fois sur les prochaines heures avec les bougies
    passées du même moment de la journée, plus l'historique des signaux passés de même sens.
  • Risk Manager : PASS / BLOCK avant tout envoi (taille arrondie au lot, perte max, gain:risque, stop trop
    serré, fenêtre horaire, trades par jour, fermeture du vendredi).
  • Opening Range Breakout : 1re clôture hors du range des 15 premières minutes de Londres et de New York.
  • News Monitor : titres Yahoo Finance sur l'or donnés à Claude (des pistes, pas des faits).
  • Price Alerts : rappel avant la fermeture du vendredi si un trade envoyé est encore ouvert.
Le bot ne passe jamais d'ordre : il t'envoie des alertes, tu décides.

Données : Hyperliquid GOLD (temps réel, calé sur l'or au comptant) → Kraken PAXG/USD → Yahoo GC=F (retardé).

v3 — multi-stratégies : 5 stratégies de fond (D1, momentum 60 jours, H4, H1, régime) votent sur chaque signal. Il part avec
la majorité (3/5), ou seul si Claude lui donne au moins 8/10. News trades signalés après les annonces USD fortes. Aucun trade envoyé entre minuit et 8h. Analyse du soir (21h30) relue avant
chaque trade du lendemain. Chaque trade envoyé est suivi avec ses prix figés et s'arrête net au SL.

Utilisation :
  python bot.py            -> une vérification puis s'arrête (utilisé par GitHub)
  python bot.py --loop     -> tourne en continu, vérifie chaque minute
  python bot.py --bilan    -> envoie tout de suite le bilan de la semaine en cours
  python bot.py --test     -> bilan de santé complet (aussi en envoyant /test au bot sur Telegram)

Secrets (variables d'environnement) : TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, ANTHROPIC_API_KEY

Ce n'est pas un conseil financier. Testez avant de risquer de l'argent réel.
"""

import contextlib
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import timedelta

import numpy as np
import pandas as pd

import strategies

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


# Range d'ouverture (Opening Range Breakout) : les N premières minutes de Londres et de New York
ORB_SESSIONS = (("Londres", "Europe/London", 8 * 60), ("New York", NY, 9 * 60 + 30))


def orb_signals(df, cfg):
    """Cassure du range d'ouverture : la 1re bougie CLÔTURÉE au-dessus du haut (achat) ou sous le bas (vente)
    du range des `orb_minutes` premières minutes, dans les `orb_window_minutes` après l'ouverture.
    Une seule cassure par côté, par session et par jour. Une mèche ne compte pas, seule la clôture."""
    n = len(df)
    up, dn = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    name = np.array([""] * n, dtype=object)
    rhi_out, rlo_out = np.full(n, np.nan), np.full(n, np.nan)
    if n < 3:
        return up, dn, name, rhi_out, rlo_out
    bar_min = float(pd.Series(df.index[1:] - df.index[:-1]).median().total_seconds() / 60)
    orm, win = cfg.get("orb_minutes", 15), cfg.get("orb_window_minutes", 120)
    if bar_min <= 0 or bar_min > orm:  # 1h : impossible de mesurer un range de 15 minutes
        return up, dn, name, rhi_out, rlo_out
    need = int(round(orm / bar_min))
    c, h, l = df["Close"].values, df["High"].values, df["Low"].values
    for sname, tz, start in ORB_SESSIONS:
        loc = df.index.tz_convert(tz)
        m = np.asarray(loc.hour * 60 + loc.minute)
        day = np.asarray(loc.date)
        in_rng = (m >= start) & (m < start + orm)
        in_win = (m >= start + orm) & (m < start + win)
        s = pd.DataFrame({"d": day, "h": h, "l": l})
        rng = s[in_rng].groupby("d").agg(hi=("h", "max"), lo=("l", "min"), n=("h", "size"))
        rng = rng[rng["n"] >= need]  # range complet seulement
        rhi = s["d"].map(rng["hi"]).to_numpy(dtype=float)
        rlo = s["d"].map(rng["lo"]).to_numpy(dtype=float)
        with np.errstate(invalid="ignore"):
            ux = in_win & (c > rhi)
            dx = in_win & (c < rlo)
        first_u = ux & (pd.Series(ux).groupby(day).cumsum().to_numpy() == 1)
        first_d = dx & (pd.Series(dx).groupby(day).cumsum().to_numpy() == 1)
        for arr, mask in ((up, first_u), (dn, first_d)):
            arr |= mask
            name[mask] = sname
            rhi_out[mask], rlo_out[mask] = rhi[mask], rlo[mask]
    return up, dn, name, rhi_out, rlo_out


# PAXG (Kraken) bouge moins que le vrai XAUUSD : ATR mesuré ~1,6× plus petit en 5m et ~1,4× en 15m (14-15/12/2026).
PAXG_ATR_FACTOR = {"1m": 1.6, "5m": 1.6, "15m": 1.4, "30m": 1.3, "1h": 1.2}
# Distance minimum du SL, en ATR du vrai XAUUSD (sous cette distance, le bruit du marché sort le trade).
MIN_SL_ATR = {"1m": 2.5, "5m": 2.5, "15m": 2.0, "30m": 2.0, "1h": 2.0}


def per_tf(cfg, key, tf, default):
    """Réglage par unité de temps : {"5m": 2.5, "15m": 2.0}, ou un seul nombre pour toutes."""
    v = cfg.get(key, default)
    return float(v.get(tf, default.get(tf, 2.0)) if isinstance(v, dict) else v)


def stop_level(price, sl, d, row, cfg, skip_far=False):
    """SL définitif : jamais plus près que le minimum en ATR réel. Trop loin : SL de secours, ou None si `skip_far`."""
    atr, floor = float(row["atrSL"]), float(row["minSL"])
    far = cfg["max_sl_atr"] * atr
    if skip_far and (abs(price - sl) > far or (price - sl) * d <= 0):
        return None
    if abs(price - sl) > far or (price - sl) * d <= 0:
        sl = price - d * cfg["atr_stop"] * atr
    if abs(price - sl) < floor:
        sl = price - d * floor
    return sl


def compute(df, cfg, htf_rule, cadre=None):
    c, h, l, o = df["Close"], df["High"], df["Low"], df["Open"]
    x = pd.DataFrame(index=df.index)
    x["emaF"] = ema(c, cfg["ema_fast"])
    x["emaM"] = ema(c, cfg["ema_mid"])
    x["emaS"] = ema(c, cfg["ema_slow"])
    x["atr"] = rma(true_range(df), cfg["atr_length"])
    bar = pd.Series(df.index[1:] - df.index[:-1]).median()  # l'unité de temps vient des bougies (30m et 1h ont la même UT sup.)
    tf = next((k for k, v in TIMEFRAMES.items() if v[3] == bar), "5m")
    x["atrSL"] = x["atr"] * (per_tf(cfg, "paxg_atr_factor", tf, PAXG_ATR_FACTOR) if df.attrs.get("paxg") else 1.0)
    x["minSL"] = x["atrSL"] * per_tf(cfg, "min_sl_atr", tf, MIN_SL_ATR)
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
    x["orbL"], x["orbS"], x["orbName"], x["orHi"], x["orLo"] = orb_signals(df, cfg)

    mode = cfg["entry_mode"]
    use_pb = mode in ("both", "pullback")
    use_bo = mode in ("both", "breakout")
    use_orb = bool(cfg.get("orb_trigger", True))
    trig_l = (x["pbL"] & use_pb) | (x["boL"] & use_bo) | (x["orbL"] & use_orb)
    trig_s = (x["pbS"] & use_pb) | (x["boS"] & use_bo) | (x["orbS"] & use_orb)
    allow_l = cfg["direction"] in ("both", "long")
    allow_s = cfg["direction"] in ("both", "short")
    x["longSetup"] = allow_l & trig_l & (x["scoreL"] >= cfg["min_score"])
    x["shortSetup"] = allow_s & trig_s & (x["scoreS"] >= cfg["min_score"])

    x["structL"] = l.rolling(cfg["sl_lookback"]).min() - cfg["sl_buffer_atr"] * x["atr"]
    x["structS"] = h.rolling(cfg["sl_lookback"]).max() + cfg["sl_buffer_atr"] * x["atr"]
    add_cadre(df, x, cadre)
    add_trend_signals(df, x, cfg, tf)
    return x


# ───────────────────────────── cadre multi-stratégies (D1, H4, H1) ─────────────────────────────
# Cinq stratégies votent sur le sens du trade, calculées seulement sur des bougies terminées :
#   1. Tendance D1 : clôture de la veille par rapport à l'EMA 50 journalière (suivi de tendance).
#   2. Momentum 60 jours : prix plus haut ou plus bas qu'il y a 60 séances (Moskowitz, Ooi & Pedersen 2012).
#   3. Tendance H4 : EMA 20/50 et position du prix.
#   4. Tendance H1 : EMA 20/50 et position du prix.
#   5. Régime : journée déjà volatile (range ≥ 0,8 ATR journalier ; l'élan intraday est plus fort ces jours-là,
#      Gao, Han, Li & Zhou 2018) ou marché comprimé (ADX H1 < 18), d'où partent les nouveaux mouvements.
VOTE_LABELS = ["Tendance D1", "Momentum 60 jours", "Tendance H4", "Tendance H1", "Régime favorable"]


def day_ord(idx):
    return np.array([d.toordinal() for d in ny_day(idx)], dtype=np.int64)


def build_cadre(h1, d1=None, h4=None):
    """Prépare D1 / H4 / H1 à partir des bougies 1h (ou de bougies D1 et H4 fournies si l'historique 1h est court)."""
    def side(z):
        c = z["Close"]
        a, b = ema(c, 20), ema(c, 50)
        return np.where((a > b) & (c > b), 1, np.where((a < b) & (c < b), -1, 0))

    k = day_ord(h1.index)
    g = h1.groupby(k)
    days = pd.DataFrame({"Open": g["Open"].first(), "High": g["High"].max(), "Low": g["Low"].min(), "Close": g["Close"].last()})
    if len(days) < 75:
        if d1 is None:
            raise RuntimeError(f"historique journalier trop court ({len(days)} jours)")
        o = np.array([i.date().toordinal() for i in d1.index], dtype=np.int64)
        old = d1[["Open", "High", "Low", "Close"]].set_axis(o)
        old = old[(old.index < days.index[0]) & ((old.index - 1) % 7 < 5)]  # sans samedi ni dimanche
        days = pd.concat([old, days])
    c = days["Close"]
    atr_d = rma(true_range(days), 14)
    D = dict(day=days.index.to_numpy(), trend=np.sign(c - ema(c, 50)).to_numpy(), mom=np.sign(c - c.shift(60)).fillna(0).to_numpy(),
             atr=atr_d.to_numpy(), hi=days["High"].to_numpy(), lo=days["Low"].to_numpy(), close=c.to_numpy())
    z4 = h4 if h4 is not None else resample_ohlc_off(h1, "4h", "2h")
    _, _, adx = dmi(h1, 14)
    return dict(D=D, H4=((z4.index + pd.Timedelta("4h")).as_unit("ns").asi8, side(z4)),
                H1=((h1.index + pd.Timedelta("1h")).as_unit("ns").asi8, side(h1), adx.to_numpy()), h1=h1, days=days)


def resample_ohlc_off(df, rule, offset):
    return df.resample(rule, label="left", closed="left", offset=offset).agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna(subset=["Close"])


def add_cadre(df, x, cadre):
    """Ajoute à chaque bougie la valeur du cadre connue à sa clôture (jamais de bougie D1/H4/H1 non terminée)."""
    cols = ("vD1", "vMom", "vH4", "vH1", "vReg", "pdh", "pdl", "pdc", "dATR", "usedR", "adxH1")
    if cadre is None or len(df) < 2:
        for c in cols:
            x[c] = 0.0 if c.startswith("v") else np.nan
        return
    D = cadre["D"]
    k = day_ord(df.index)
    pos = np.searchsorted(D["day"], k, side="left") - 1  # dernier jour TERMINÉ
    ok = pos >= 0
    pick = lambda a: np.where(ok, a[np.maximum(pos, 0)].astype(float), np.nan)
    x["vD1"], x["vMom"] = np.nan_to_num(pick(D["trend"])), np.nan_to_num(pick(D["mom"]))
    x["pdh"], x["pdl"], x["pdc"], x["dATR"] = pick(D["hi"]), pick(D["lo"]), pick(D["close"]), pick(D["atr"])
    bar = pd.Series(df.index[1:] - df.index[:-1]).median()
    known = (df.index + bar).as_unit("ns").asi8
    for name, (t_, v, *rest) in (("vH4", cadre["H4"]), ("vH1", cadre["H1"])):
        p_ = np.searchsorted(t_, known, side="right") - 1
        x[name] = np.where(p_ >= 0, v[np.maximum(p_, 0)].astype(float), 0.0)
        if rest:
            x["adxH1"] = np.where(p_ >= 0, rest[0][np.maximum(p_, 0)], np.nan)
    g = df.groupby(k)
    x["usedR"] = ((g["High"].cummax() - g["Low"].cummin()) / x["dATR"]).to_numpy()
    x["vReg"] = ((x["usedR"] >= 0.8) | (x["adxH1"] < 18)).astype(float)


def votes_of(row, d):
    """Avis des 5 stratégies sur un trade de sens d : liste de vrai/faux dans l'ordre de VOTE_LABELS."""
    return [bool(row["vD1"] == d), bool(row["vMom"] == d), bool(row["vH4"] == d), bool(row["vH1"] == d), bool(row["vReg"] > 0)]


def vote_passes(v, cfg):
    """La majorité suffit : au moins `vote_min` stratégies de fond sur 5 (3 par défaut)."""
    return sum(v) >= cfg.get("vote_min", 3)


# Résultat moyen par trade selon le nombre de stratégies d'accord (toutes méthodes, XAUUSD 2021-2026, frais compris)
VOTE_STATS = {0: -0.09, 1: -0.09, 2: -0.09, 3: -0.11, 4: 0.03, 5: 0.19}  # Confluence 30m et Tendance 1h, 5 ans, frais compris
VOTE_ICON = {5: "🟢 FORT", 4: "🟡 MOYEN", 3: "🟠 JUSTE"}


def vote_line(v):
    n = sum(v)
    avg = f"{VOTE_STATS[n]:+.2f}R".replace(".", ",")
    return (f"🗳️ Accord *{n}/5* {VOTE_ICON.get(n, '🔴 FAIBLE')} (au test : {avg} par trade)\n"
            + " · ".join(("✅" if ok else "❌") + lab for ok, lab in zip(v, VOTE_LABELS)))


def add_trend_signals(df, x, cfg, tf):
    """Méthode « Tendance H1 » : quatre déclencheurs classiques. Le vote des stratégies de fond décide ensuite si le
    signal part. Si des déclencheurs existent dans les deux sens, le sens le mieux soutenu par le vote est gardé.
    SL à `trend_sl_atr` ATR (2), TP à 1R / 2R / 3R."""
    n = len(df)
    sig, trig, zone = np.zeros(n, dtype=int), np.array([""] * n, dtype=object), np.array([""] * n, dtype=object)
    score, checks = np.zeros(n, dtype=int), np.empty(n, dtype=object)
    if tf == "1h":
        O, H, L, C = df["Open"], df["High"], df["Low"], df["Close"]
        e20 = ema(C, 20)
        up, dn = C > H.rolling(20).max().shift(1), C < L.rolling(20).min().shift(1)
        pdh, pdl = x["pdh"], x["pdl"]
        T = [
            ("Cassure 20 bougies", up & ~up.shift(1, fill_value=False), dn & ~dn.shift(1, fill_value=False)),
            ("Repli sur EMA 20", (L.rolling(5).min() <= e20) & (C > e20) & (C > H.shift(1)) & (C > O),
             (H.rolling(5).max() >= e20) & (C < e20) & (C < L.shift(1)) & (C < O)),
            ("Cassure du plus haut/bas de la veille", (C > pdh) & (C.shift(1) <= pdh), (C < pdl) & (C.shift(1) >= pdl)),
            ("Prise de liquidité de la veille", (L < pdl) & (C > pdl) & (C > O), (H > pdh) & (C < pdh) & (C < O)),
        ]
        votes = {d: (x[["vD1", "vMom", "vH4", "vH1"]].to_numpy() == d).sum(axis=1) + (x["vReg"].to_numpy() > 0) for d in (1, -1)}
        has = {1: np.logical_or.reduce([np.asarray(b) for _, b, _ in T]), -1: np.logical_or.reduce([np.asarray(q) for _, _, q in T])}
        sc = {d: np.where(has[d], votes[d], -1) for d in (1, -1)}
        for i in np.flatnonzero((has[1] | has[-1]) & (sc[1] != sc[-1])):
            d = 1 if sc[1][i] > sc[-1][i] else -1
            names = [nm for nm, b, q in T if (b if d == 1 else q).iloc[i]]
            sig[i], trig[i] = d, names[0]
            checks[i] = votes_of(x.iloc[i], d)
            score[i] = sum(checks[i])
            zone[i] = "Déclencheurs : " + ", ".join(names)
    k = cfg.get("trend_sl_atr", 2.0) * x["atrSL"]
    allow = cfg.get("direction", "both")
    x["tendanceL"], x["tendanceS"] = (sig == 1) & (allow in ("both", "long")), (sig == -1) & (allow in ("both", "short"))
    x["tendanceStopL"], x["tendanceStopS"] = df["Close"] - k, df["Close"] + k
    x["tendanceScore"], x["tendanceChecks"], x["tendanceTrig"], x["tendanceZone"] = score, checks, trig, zone


# ───────────────────────────── trade simulation (same rules as the indicator) ─────────────────────────────
def manage_bar(t, hi, lo, ts, cfg):
    """Gère un trade ouvert sur une bougie (SL, TP1 → break-even, TP2 → SL au TP1, TP3). Retourne (événements, clôturé)."""
    p1f = cfg["tp1_percent"] / 100.0
    p2f = min(cfg["tp2_percent"], 100 - cfg["tp1_percent"]) / 100.0
    has_tp3 = max(0.0, 1.0 - p1f - p2f) > 1e-4
    tp1r, tp2r, tp3r = cfg["tp1_r"], cfg["tp2_r"], cfg["tp3_r"]
    events = []
    lng = t["dir"] == 1
    hit = lambda lvl: hi >= lvl if lng else lo <= lvl
    stop_hit = lo <= t["stop"] if lng else hi >= t["stop"]
    closed, new_stop, kind = False, None, None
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
        events.append(dict(time=ts, type="exit", kind=kind, trade=dict(t)))
    return events, closed


ZONE_METHODS = ("tendance",)


def signal_of(row, method):
    if method in ZONE_METHODS:
        return 1 if row[method + "L"] else (-1 if row[method + "S"] else 0)
    return 1 if row["longSetup"] else (-1 if row["shortSetup"] else 0)


def make_trade(row, price, ts, sig, method, cfg):
    """Trade complet (entrée à la clôture, SL = 1R, TP1 = 1R, TP2 = 2R, TP3 = 3R), ou None si le SL est trop loin."""
    zone, lng = method in ZONE_METHODS, sig == 1
    if np.isnan(row["atr"]):
        return None
    pre = method + "Stop" if zone else "struct"
    sl = stop_level(price, row[pre + ("L" if lng else "S")], sig, row, cfg, skip_far=zone)
    if sl is None or abs(price - sl) <= 0:
        return None
    price, sl = float(price), float(sl)
    risk = abs(price - sl)
    p1f = cfg["tp1_percent"] / 100.0
    p2f = min(cfg["tp2_percent"], 100 - cfg["tp1_percent"]) / 100.0
    t = dict(dir=sig, entry=price, stop=sl, sl0=sl, risk=risk,
             tp1=price + sig * cfg["tp1_r"] * risk, tp2=price + sig * cfg["tp2_r"] * risk, tp3=price + sig * cfg["tp3_r"] * risk,
             hit1=False, hit2=False, remaining=1.0, realized=0.0, stop_r=-1.0,
             has_tp3=max(0.0, 1.0 - p1f - p2f) > 1e-4, opened=ts, method=method, votes=votes_of(row, sig))
    if zone:
        t.update(score=int(row[method + "Score"]), trigger=row[method + "Trig"], checks=[bool(c) for c in row[method + "Checks"]],
                 detail=row[method + "Zone"])
    else:
        t.update(score=int(row["scoreL"] if lng else row["scoreS"]),
                 trigger=("Pullback" if (row["pbL"] if lng else row["pbS"])
                          else "Breakout" if (row["boL"] if lng else row["boS"]) else f"ORB {row['orbName']}"),
                 checks=[bool(row[k + ("L" if lng else "S")]) for k in ("c1", "c2", "c3", "c4")] + [bool(row["c5"])])
    return t


def simulate(df, x, cfg, method="confluence"):
    """Rejoue une méthode bougie par bougie (historique pour la Time Machine et /test). Retourne (événements, trade ouvert)."""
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
            evs, closed = manage_bar(t, H[i], L[i], ts, cfg)
            events += evs
            if closed:
                day_r += t["realized"]
                t = None
                if cfg["daily_stop"] and not day_locked and day_r <= -cfg["daily_stop_r"]:
                    day_locked = True
                    events.append(dict(time=ts, type="daystop", day_r=day_r))

        # 2) new signal (one trade at a time)
        if t is None and not (cfg["daily_stop"] and day_locked):
            row = x.iloc[i]
            sig = signal_of(row, method)
            if sig != 0:
                t = make_trade(row, C[i], ts, sig, method, cfg)
                if t is not None:
                    events.append(dict(time=ts, type="entry", trade=dict(t)))
    return events, t




# ───────────────────────────── sending ─────────────────────────────
def is_night(cfg_or_none=None, now=None):
    """Vrai pendant les heures calmes (minuit - 8h à Paris par défaut) : aucun nouveau trade n'est envoyé."""
    a, b = (cfg_or_none or {}).get("quiet_hours_paris", ["00:00", "08:00"])
    p = (now or pd.Timestamp.now(tz="UTC")).tz_convert(PARIS)
    m, a, b = p.hour * 60 + p.minute, hm(a), hm(b)
    return (a <= m < b) if a <= b else (m >= a or m < b)


def send(text, buttons=None, silencieux=False):
    token = (os.getenv("TELEGRAM_TOKEN") or "").strip()
    chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not (token and chat):
        print("----- (mode test : TELEGRAM_TOKEN / TELEGRAM_CHAT_ID non définis) -----\n" + text + "\n"
              + (" | ".join(b["text"] for row in buttons.get("inline_keyboard") or buttons["keyboard"] for b in row) + "\n" if buttons else ""))
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    # 1er essai avec mise en forme ; si Telegram la refuse, renvoi en texte simple
    quiet = {"disable_notification": "true"} if silencieux or is_night() else {}  # la nuit : sans sonnerie
    if buttons:
        quiet["reply_markup"] = json.dumps(buttons)  # boutons sous le message (No trade / 1 position / 3 positions)
    for payload in ({"chat_id": chat, "text": text, "parse_mode": "Markdown", **quiet},
                    {"chat_id": chat, "text": text.replace("*", ""), **quiet}):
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


# ───────────────────────────── trades pris : No trade / 1 position / 3 positions ─────────────────────────────
# Sous chaque trade, 3 boutons. Tu réponds quand tu veux (même après la fin du trade) ; le bot lit ta réponse
# à son passage suivant (5 minutes max) et calcule TES R :
#   1 position  → fermée au TP1 : SL = -1R, TP1 = +1R
#   3 positions → la 1re fermée au TP1, la 2e au TP2, la 3e au TP3 ; les positions restantes suivent le SL du bot
#                 (break-even après TP1, niveau du TP1 après TP2)
#                 SL = -3R · TP1 puis BE = +1R · TP2 puis SL au TP1 = 1+2+1 = +4R · TP3 = 1+2+3 = +6R
PRIS_LABEL = {0: "❌ No trade", 1: "1️⃣ 1 position", 3: "3️⃣ 3 positions"}
PRIS_TXT = {0: "no trade", 1: "1 position", 3: "3 positions"}


def pris_keyboard(tid, choice=None, exec_btn=True):
    """Boutons sous CHAQUE trade. Ligne 1 : ta réponse (No trade, 1 ou 3 positions), le choix déjà fait est coché ✅.
    Ligne 2 : ⚡ Démo trade, 🏆 FTMO trade, 💼 Live trade = exécution immédiate sur ce compte, cochée une fois faite."""
    rows = [[{"text": ("✅ " if n == choice else "") + PRIS_LABEL[n], "callback_data": f"p|{n}|{tid}"} for n in PRIS_LABEL]]
    cfg = DEMO["cfg"]
    if exec_btn and cfg:
        rows.append([{"text": ("✅ " if fait(c, tid) else "") + texte, "callback_data": f"{COMPTES[c]['bouton']}|{tid}"}
                     for c, texte in (("demo", "⚡ Démo trade"), ("ftmo", "🏆 FTMO trade"), ("live", "💼 Live trade"))
                     if cconf(cfg, c)["bouton"] and (c == "live" or compte_on(cfg, c))])  # live : montré même avant d'être relié (il explique quoi faire)
    return {"inline_keyboard": [x for x in rows if x]}


def encore_jouable(state, tid):
    """Vrai si le trade est encore en cours : ses boutons d'exécution restent affichés."""
    return tid.startswith("TEST") or tid in state.get("suivis", {}) or any(v.get("tid") == tid for v in moteur_state(state)["virt"].values())


def r_positions(t, kind, n, cfg):
    """R de TON trade avec `n` positions égales (chacune risque 1R) : la k-ième se ferme au TPk, sinon au SL du moment.
    `kind` = None tant que le trade est en cours : on compte alors seulement les positions déjà fermées."""
    if n <= 0:
        return 0.0
    levels = [cfg["tp1_r"], cfg["tp2_r"], cfg["tp3_r"]]
    hits = [bool(t.get("hit1")), bool(t.get("hit2")), kind == "tp3"]
    if kind is None:
        return float(sum(levels[k] for k in range(min(n, 3)) if hits[k]))
    out_r = t["stop_r"] if kind in ("stop", "be", "trail") else levels[1] if kind == "tp2" else levels[2]
    return float(sum(levels[k] if k < 3 and hits[k] else out_r for k in range(n)))


def pris_line(t, kind, n, cfg):
    """Ligne « ton résultat » ajoutée aux messages TP/SL quand tu as dit comment tu as pris le trade."""
    if n == 0:
        return "🙅 Tu n'as pas pris ce trade : 0R pour toi."
    r = r_positions(t, kind, n, cfg)
    if kind is not None:
        return f"👤 *Ton résultat ({PRIS_TXT[n]}) : {rtxt(r)}*"
    left = n - sum(1 for k in range(min(n, 3)) if [t.get("hit1"), t.get("hit2"), False][k])
    return (f"👤 Tes positions : {rtxt(r)} encaissés"
            + (f", {left} position{'s' if left > 1 else ''} en cours" if left else " · trade terminé pour toi"))


def tg_call(method, params):
    """Appel simple à l'API Telegram (réponse aux boutons, mise à jour des boutons). Les erreurs sont ignorées."""
    token = (os.getenv("TELEGRAM_TOKEN") or "").strip()
    if not token:
        return
    try:
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=urllib.parse.urlencode(params).encode())
        urllib.request.urlopen(req, timeout=20).close()
    except Exception as e:  # noqa: BLE001
        print(f"Telegram {method} : {e}")


def record_pris(state, cfg, tid, n, msg):
    """Enregistre ta réponse à un bouton ; si le trade est déjà fini, envoie tout de suite ton résultat."""
    old = state.setdefault("pris", {}).get(tid)
    state["pris"][tid] = n
    chat = msg.get("chat", {}).get("id")
    if msg.get("message_id") and old != n:
        tg_call("editMessageReplyMarkup", {"chat_id": chat, "message_id": msg["message_id"],
                                            "reply_markup": json.dumps(pris_keyboard(tid, n, encore_jouable(state, tid)))})
    done = [j for j in state.get("journal", []) + state.get("journal_meca", []) if j.get("tid") == tid]
    ref = ref_trade(tid)
    if done and old != n:
        r = done[-1].get(f"r{n}", 0.0) if n else 0.0
        print(f"Trade {ref} (déjà terminé) : {PRIS_LABEL[n]} → {rtxt(r)}")  # pas de message : le ✅ suffit
    elif old != n:
        print(f"Trade {tid} : {PRIS_LABEL[n]}")


# ───────────────────────────── comptes : démo, FTMO, live (Brokersocket) ─────────────────────────────
# Chaque compte MT5 est relié à Brokersocket (service cloud : le bot tourne sur GitHub, sans Windows ni MT5 ouvert).
# Secrets GitHub : BROKERSOCKET_API_KEY + BROKERSOCKET_ACCOUNT_ID (démo), FTMO_ACCOUNT_ID (FTMO), LIVE_ACCOUNT_ID (argent réel).
# FTMO_API_KEY et LIVE_API_KEY ne servent que si le compte est dans un autre espace Brokersocket (autre clé).
# Réglages : bloc "comptes" de config.json. Le risque de chaque stratégie y est donné par signal, toutes positions comprises :
#   - "usd" : en dollars (FTMO) ;  - "pct" : en % du solde (démo, live). Une stratégie absente n'est jamais prise sur ce compte.
# Le lot est calculé à chaque trade : risque ÷ perte de 0,01 lot jusqu'au SL. Si même le plus petit lot risque trop, le trade est refusé.
# Garde-fous : la démo refuse un compte réel, FTMO refuse un compte non FTMO, et le live ne passe AUCUN ordre tant que
# tu ne l'as pas activé toi-même dans Telegram (💼 Compte live).
COMPTES = {
    "ftmo": dict(nom="FTMO", titre="🏆 *FTMO*", tag="FT", bouton="f", icone="🏆", env=("FTMO_ACCOUNT_ID", "FTMO_API_KEY")),
    "live": dict(nom="Compte live", titre="💼 *Compte live*", tag="LV", bouton="v", icone="💼", env=("LIVE_ACCOUNT_ID", "LIVE_API_KEY")),
    "demo": dict(nom="Démo", titre="⚡ *Démo*", tag="XB", bouton="x", icone="⚡", env=("BROKERSOCKET_ACCOUNT_ID", "")),
}
COMPTE_COMMUN = {
    "actif": False, "auto": True, "auto_votes": 5, "auto_niveaux": [], "bouton": True, "unite": "pct", "risques": {}, "risque_bouton": 0, "risque_bouton_max": 0,
    "positions": 4, "tp4_r": 4.0,       # or 5/5 : de 1 à 4 positions (TP1 à TP4), autant que le risque le permet
    "ecart_max_r": 0.5,                 # refus si le prix est déjà parti de plus de 0,5R vers le TP1
    "age_max_minutes": 240,             # bouton refusé si le trade a plus de 4 h
    "lots_max": {"or": 10.0, "nas": 100.0},
}
FRAIS = {"or": 0.40, "nas": 1.5}        # spread compté dans le calcul du risque (au minimum)
DEMO = {"cfg": None, "state": None}     # contexte du passage en cours (rempli par contexte)
EN_COURS = {"c": "demo"}                # compte visé par les appels Brokersocket


class DemoError(Exception):
    pass


def cfg_now():
    return DEMO["cfg"] or json.load(open(CONFIG_FILE))


def contexte(cfg, state):
    DEMO["cfg"], DEMO["state"] = cfg, state
    for c in COMPTES:
        cstate(state, c)


def cstate(state, c):
    s = state.setdefault(c, {})
    s.setdefault("trades", {})
    return s


def cconf(cfg, c):
    return {**COMPTE_COMMUN, **((cfg.get("comptes") or {}).get(c) or {})}


def ids_compte(c):
    """(clé API, identifiant Brokersocket) du compte."""
    acc, cle = COMPTES[c]["env"]
    return ((os.getenv(cle, "").strip() if cle else "") or os.getenv("BROKERSOCKET_API_KEY", "").strip(), os.getenv(acc, "").strip())


def compte_on(cfg, c):
    """Compte relié (secrets en place). Deux comptes ne peuvent jamais partager le même identifiant."""
    cle, acc = ids_compte(c)
    return bool(cconf(cfg, c)["actif"] and cle and acc and all(acc != ids_compte(o)[1] for o in COMPTES if o != c))


def empreinte(c):
    return f"{zlib.crc32(ids_compte(c)[1].encode()):08x}"


def live_allume(state):
    """Vrai seulement si TU as activé le live dans Telegram, pour CE compte."""
    s = cstate(state, "live")
    return bool(s.get("allume") and s.get("empreinte") == empreinte("live"))


def compte_actif(cfg, state, c):
    """Vrai si de nouveaux trades peuvent partir sur ce compte."""
    return compte_on(cfg, c) and (c != "live" or live_allume(state))


@contextlib.contextmanager
def compte_env(c):
    """Dirige les appels Brokersocket vers ce compte, puis remet le précédent."""
    old, EN_COURS["c"] = EN_COURS["c"], c
    try:
        yield
    finally:
        EN_COURS["c"] = old


def bs_call(method, path, body=None, key=None, timeout=40):
    """Appel REST Brokersocket (compte MT5 dans le cloud). `key` = clé d'idempotence : le même ordre ne part jamais deux fois."""
    cle, acc = ids_compte(EN_COURS["c"])
    headers = {"Authorization": "Bearer " + cle, "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "bot-xauusd"}
    if key:
        headers["Idempotency-Key"] = key
    for essai in range(3):
        req = urllib.request.Request(f"https://api.brokersocket.com/v1/accounts/{acc}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                txt = r.read().decode()
                return json.loads(txt) if txt else None
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="ignore")[:300]
            if method == "GET" and e.code in (429, 503, 504) and essai < 2:  # lecture seulement : un ordre n'est jamais renvoyé ici
                time.sleep(2 + 2 * essai)
                continue
            try:
                j = json.loads(msg)
                msg = f"{j.get('error', '')} {j.get('message', '')}".strip() or msg
            except Exception:  # noqa: BLE001
                pass
            raise DemoError(f"Brokersocket {e.code} : {msg}") from None
        except Exception as e:  # noqa: BLE001
            raise DemoError(f"Brokersocket injoignable ({e})") from None


def _positions():
    return [dict(id=str(p["ticket"]), symbol=p.get("symbol"), type=str(p.get("type", "")).upper(), volume=float(p.get("volume") or 0),
                 openPrice=p.get("price_open"), stopLoss=p.get("sl"), takeProfit=p.get("tp"), comment=str(p.get("comment") or ""),
                 profit=p.get("profit"), prix=p.get("price_current")) for p in (bs_call("GET", "/positions") or [])]


def lire_compte(c):
    """Solde, équité, devise… Vérifie que c'est bien le compte attendu : sinon AUCUN ordre."""
    for essai in range(3):  # juste après une reconnexion, le solde peut arriver vide
        a = bs_call("GET", "") or {}
        if a.get("balance") is not None and a.get("equity") is not None:
            break
        if essai < 2:
            time.sleep(5)
    else:
        raise DemoError("solde du compte momentanément indisponible chez Brokersocket")
    genre, serveur = str(a.get("trade_mode") or "").lower(), str(a.get("server") or "")
    ftmo = "FTMO" in f"{serveur} {a.get('company') or ''}".upper()
    if c == "demo" and not ("demo" in genre or (not genre and "demo" in serveur.lower())):
        raise DemoError(f"compte non démo ({genre or 'type inconnu'}, serveur {serveur or '?'}) : AUCUN ordre passé")
    if c == "ftmo" and not ftmo:
        raise DemoError(f"ce compte n'est pas un compte FTMO ({serveur or '?'}) : AUCUN ordre passé")
    if c == "live" and (ftmo or genre != "real"):
        raise DemoError(f"ce compte n'est pas un compte réel personnel ({genre or 'type inconnu'}, serveur {serveur or '?'}) : AUCUN ordre passé")
    return dict(solde=float(a["balance"]), equite=float(a["equity"]), devise=str(a.get("currency") or "USD"), serveur=serveur,
                broker=str(a.get("company") or ""), genre=genre, levier=a.get("leverage"), libre=a.get("margin_free"),
                ordres=a.get("trade_allowed", True))


def est_cent(info):
    return info["devise"].upper() in ("USC", "EUC", "GBC", "CENT")


def argent(v, info=None, signe=False):
    """Montant lisible ; sur un compte Cent, les centimes sont convertis en dollars."""
    v = float(v)
    dev = {"EUR": "€", "EUC": "€", "GBP": "£", "GBC": "£"}.get(info["devise"].upper(), "$") if info else "$"
    if info and est_cent(info):
        v /= 100
    v = 0.0 if abs(v) < 0.005 else v
    return (f"{v:+,.2f}" if signe else f"{v:,.2f}" if abs(v) < 1000 else f"{v:,.0f}").replace(",", " ").replace(".", ",") + f" {dev}"


def lot_txt(v):
    return f"{v:.2f}".replace(".", ",")


PREFIXES = {"or": ("XAUUSD", "GOLD"), "nas": ("US100.CASH", "NAS100", "US100", "USTEC", "USTECH", "NDX100")}


def fiche(state, c, marche):
    """(symbole exact chez ce broker, sa fiche). Le compte doit être sélectionné. Jamais un contrat à terme ni un symbole fermé."""
    noms = cstate(state, c).setdefault("symboles", {})
    if cstate(state, c).get("symboles_pour") != empreinte(c):  # autre compte : on recherche les symboles à nouveau
        noms.clear()
        cstate(state, c)["symboles_pour"] = empreinte(c)
    lire = lambda s: bs_call("GET", f"/symbols/{urllib.parse.quote(s)}") or {}
    if noms.get(marche):
        x = lire(noms[marche])
        if x.get("contract_size"):
            return noms[marche], x
    tous = [str(x.get("name") or x.get("symbol") if isinstance(x, dict) else x) for x in (bs_call("GET", "/symbols") or [])]
    for pre in PREFIXES[marche]:
        for s in sorted((s for s in tous if s.upper().startswith(pre) and "FT" not in s.upper()[len(pre):] and "FUT" not in s.upper()
                         and ".CRP" not in s.upper()), key=len):
            x = lire(s)
            if x.get("contract_size") and x.get("trade_mode", 4) == 4 and x.get("trading", "full") == "full":
                noms[marche] = s
                return s, x
    raise DemoError(f"{'or' if marche == 'or' else 'Nasdaq'} introuvable chez ce broker")


def cotation(sym):
    q = bs_call("GET", f"/symbols/{urllib.parse.quote(sym)}/tick") or {}
    bid, ask = float(q.get("bid") or 0), float(q.get("ask") or 0)
    if not (500 < bid <= ask) or ask - bid > 0.0015 * bid:
        raise DemoError(f"cotation {sym} anormale ({bid} / {ask})")
    return bid, ask


def valeur_point(spec, info):
    """Perte, dans la devise du compte, de 1 lot quand le prix recule de 1 (1 $ pour l'or, 1 point pour le Nasdaq)."""
    contrat = float(spec.get("contract_size") or 0)
    lu = float(spec.get("tick_value") or 0) / float(spec["tick_size"]) if spec.get("tick_size") else 0.0
    if est_cent(info):  # le broker convertit lui-même en centimes
        v = lu or contrat * 100
    else:
        v = max(lu, contrat)
    if v <= 0:
        raise DemoError(f"fiche du symbole incomplète ({spec.get('name', '?')})")
    return v


def risque_ouvert(state, c, info):
    """Perte supplémentaire si tous les SL des positions ouvertes (même manuelles) étaient touchés."""
    total, vu = 0.0, {}
    for p in _positions():
        sl, sym = float(p["stopLoss"] or 0), str(p["symbol"])
        if not sl:
            raise DemoError("une position ouverte n'a pas de SL : aucun nouveau trade")
        if sym not in vu:
            vu[sym] = (cotation(sym), valeur_point(bs_call("GET", f"/symbols/{urllib.parse.quote(sym)}") or {}, info))
        (bid, ask), vp = vu[sym]
        total += max(bid - sl if "BUY" in p["type"] else sl - ask, 0.0) * p["volume"] * vp
    return total


# ── limites de perte ──
def reperes(cfg, state, c, info):
    """Soldes de référence du jour, de la semaine et sommet. FTMO compte depuis le solde de minuit ; live depuis l'équité."""
    s, p = cstate(state, c), pd.Timestamp.now(tz=PARIS)
    if s.get("empreinte_ref") != empreinte(c):  # nouveau compte (ex. FTMO étape 2) : on repart de zéro
        if s.get("empreinte_ref"):
            for k in ("jour", "semaine", "sommet", "objectif"):
                s.pop(k, None)
        s["empreinte_ref"] = empreinte(c)
    base = info["solde"] if c == "ftmo" else info["equite"]
    jour, lundi = p.strftime("%Y-%m-%d"), (p.tz_localize(None).normalize() - pd.Timedelta(days=p.day_of_week)).strftime("%Y-%m-%d")
    if (s.get("jour") or {}).get("date") != jour:
        s["jour"] = dict(date=jour, solde=base)
    if (s.get("semaine") or {}).get("date") != lundi:
        s["semaine"] = dict(date=lundi, solde=base)
    s["sommet"] = max(float(s.get("sommet") or 0), info["solde"])
    return s


def etat_limites(cfg, state, c, info):
    """Pertes en cours et raison d'un arrêt des nouveaux trades ('' si tout va bien)."""
    d, s = cconf(cfg, c), reperes(cfg, state, c, info)
    jour, sem = s["jour"]["solde"] - info["equite"], s["semaine"]["solde"] - info["equite"]
    out = dict(jour=jour, semaine=sem, total=0.0, stop="", fermer="")
    if c == "ftmo":
        out["total"] = float(d["solde_initial"]) - info["equite"]
        if s.get("objectif"):
            out["stop"] = f"objectif de {argent(d['objectif'])} atteint, le bot ne trade plus sur FTMO"
        elif out["total"] >= d["limite_totale"]:
            out["fermer"] = f"perte totale de {argent(out['total'])}"
        elif sem >= d["stop_semaine"] or s["semaine"].get("stop"):
            out["fermer" if sem >= d["stop_semaine"] else "stop"] = f"stop de la semaine ({argent(d['stop_semaine'])})"
        elif jour >= d["fermeture_jour"]:
            out["fermer"] = f"perte du jour de {argent(jour)}"
        elif jour >= d["stop_jour"] or s["jour"].get("stop"):
            out["stop"] = f"stop du jour ({argent(d['stop_jour'])})"
    elif c == "live":
        pj, ps = 100 * jour / max(s["jour"]["solde"], 1e-9), 100 * sem / max(s["semaine"]["solde"], 1e-9)
        out.update(pj=pj, ps=ps, pt=100 * (1 - info["equite"] / max(s["sommet"], 1e-9)))
        if out["pt"] >= d["arret_total"]:
            out["fermer"] = f"perte de {out['pt']:.0f} % depuis ton plus haut"
        elif ps >= d["stop_semaine"] or s["semaine"].get("stop"):
            out["fermer" if ps >= d["stop_semaine"] else "stop"] = f"stop de la semaine (-{d['stop_semaine']:g} %)"
        elif pj >= d["fermeture_jour"]:
            out["fermer"] = f"perte du jour de {pj:.1f} %"
        elif pj >= d["stop_jour"] or s["jour"].get("stop"):
            out["stop"] = f"stop du jour (-{d['stop_jour']:g} %)"
    if out["stop"].startswith("stop du jour"):
        s["jour"]["stop"] = True  # arrêté pour la journée, même si une position remonte ensuite
    return out


def refus_limites(cfg, state, c, info, perte):
    """Raison du refus d'un nouveau trade qui perdrait `perte` au SL, ou ''."""
    if not info["ordres"]:
        return "le trading est désactivé sur ce compte"
    e = etat_limites(cfg, state, c, info)
    if e["fermer"] or e["stop"]:
        return e["fermer"] or e["stop"]
    if c != "ftmo":
        return ""
    d = cconf(cfg, c)
    pire = risque_ouvert(state, c, info) + perte
    if e["jour"] + pire > d["limite_jour"]:
        return f"il pourrait dépasser la limite du jour ({argent(d['limite_jour'])})"
    if e["total"] + pire > d["limite_totale"]:
        return f"il pourrait dépasser la perte totale ({argent(d['limite_totale'])})"
    return ""


def taille(cfg, state, c, code, dist, marche, spec, info, spread=0.0, n_max=1, bouton=False):
    """(nombre de positions, lot de chacune, perte totale au SL). 0 position si même le plus petit lot dépasse le risque."""
    d = cconf(cfg, c)
    r = float(d["risques"].get(code) or 0)
    a_la_main = bouton and r <= 0  # stratégie hors réglage, choisie avec le bouton : petit risque, ou le plus petit lot s'il reste acceptable
    if a_la_main:
        r = float(d["risque_bouton"])
    if r <= 0 or dist <= 0:
        return 0, 0.0, 0.0
    if d["unite"] == "pct":
        r = r / 100 * info["solde"]
        sommet = float(cstate(state, c).get("sommet") or 0)
        if d.get("frein") and info["solde"] < sommet * (1 - d["frein"] / 100):
            r /= 2  # lot divisé par 2 tant que le solde est nettement sous son plus haut
    pas = float(spec.get("volume_step") or 0.01)
    mini = max(float(spec.get("volume_min") or pas), pas)
    maxi = min(float(spec.get("volume_max") or 1e9), float(d["lots_max"][marche]))
    un = (dist + max(spread, FRAIS[marche])) * valeur_point(spec, info)  # perte de 1 lot
    n = min(n_max, int(r / (un * mini) + 1e-9))
    if n < 1 and a_la_main and un * mini <= float(d["risque_bouton_max"]) * (info["solde"] / 100 if d["unite"] == "pct" else 1):
        return 1, mini, un * mini
    if n < 1:
        return 0, 0.0, un * mini
    lot = round(min(np.floor(r / n / un / pas + 1e-9) * pas, maxi), 4)
    return n, float(lot), n * lot * un


# ── ordres ──
def ordre(sym, sg, lot, sl, tp, tag, cle):
    """Ordre au marché avec SL (et TP). Retourne l'identifiant et le prix, ou lève DemoError si l'issue n'est pas sûre."""
    corps = dict(symbol=sym, type="buy" if sg == 1 else "sell", volume=lot, sl=sl, comment=tag)
    if tp:
        corps["tp"] = tp
    try:
        res = bs_call("POST", "/orders", corps, key=cle) or {}
    except DemoError as e:
        e.refus = "trade_rejected" in str(e) or "not_sent" in str(e)  # refus définitif : il faudra une nouvelle clé
        raise
    r = res.get("result") or {}
    if res.get("state") not in ("completed", "placed", "partial", "executed") or not (r.get("position") or r.get("order")):
        err = DemoError(f"ordre refusé ou non confirmé ({res.get('state', '?')} {res.get('message', '')})".replace(" )", ")"))
        err.refus = res.get("state") in ("rejected", "not_sent", "not_executed")
        raise err
    return str(r.get("position") or r.get("order")), float(r.get("price") or 0)


def deplacer_sl(pid, sl, tp):
    res = bs_call("PATCH", f"/positions/{pid}", dict(sl=sl, tp=tp or 0), key=f"sl-{pid}-{sl}-{int(time.time() // 60)}") or {}
    if res.get("state") not in ("completed", "placed", "partial", "executed"):
        raise DemoError(f"SL non déplacé ({res.get('state', '?')} {res.get('message', '')})")


def fermer(pid, volume):
    """Ferme une position. La clé change à chaque minute : un refus passé ne bloque pas l'essai suivant."""
    res = bs_call("POST", f"/positions/{pid}/close", dict(volume=volume), key=f"close-{pid}-{int(time.time() // 60)}") or {}
    if res.get("state") not in ("completed", "placed", "partial", "executed"):
        raise DemoError(f"position {pid} pas encore fermée ({res.get('state', '?')} {res.get('message', '')})")
    return float((res.get("result") or {}).get("price") or 0)


def fermer_tout(state, c):
    """Ferme toutes les positions ouvertes par le bot sur ce compte (jamais tes trades à la main). Retourne (fermées, échecs)."""
    ok, ko = 0, 0
    for p in _positions():
        if p["comment"].startswith(COMPTES[c]["tag"]):
            try:
                fermer(p["id"], p["volume"])
                s = cstate(state, c)
                s["proteges"] = (s.get("proteges", []) + [p["id"]])[-60:]
                ok += 1
            except DemoError as e:
                ko += 1
                print(f"{c} : {e}")
    return ok, ko


def encore_ouvert(state, c):
    """Vrai si le bot suit encore des positions sur ce compte."""
    return any(moteur_state(state)["pos"][c].values()) or any(not t.get("fini") for t in cstate(state, c)["trades"].values())


def garde(cfg, state, c):
    """À chaque passage : ferme tout si une limite de perte est atteinte, ou si l'objectif FTMO est atteint."""
    if c == "demo" or not (compte_actif(cfg, state, c) or (compte_on(cfg, c) and encore_ouvert(state, c))):
        return
    d, s, m = cconf(cfg, c), cstate(state, c), COMPTES[c]
    try:
        with compte_env(c):
            info = lire_compte(c)
            s["echecs"] = 0
            e = etat_limites(cfg, state, c, info)
            if c == "ftmo" and not s.get("objectif") and info["equite"] >= float(d["objectif"]):
                miennes = [p for p in _positions() if p["comment"].startswith(m["tag"])]
                if miennes and info["equite"] < float(d["objectif"]) + 3 * len(miennes) and info["solde"] < float(d["objectif"]):
                    return  # petite marge pour que l'objectif reste atteint après la fermeture
                ok, ko = fermer_tout(state, c)
                time.sleep(3 if ok else 0)
                info = lire_compte(c)
                if not ko and info["solde"] >= float(d["objectif"]):
                    s["objectif"] = pd.Timestamp.now(tz=PARIS).strftime("%d/%m/%Y")
                    send(f"🏁🏆 *OBJECTIF FTMO ATTEINT* : solde {argent(info['solde'])}\nToutes les positions du bot sont fermées et il ne prend plus "
                         "aucun trade sur FTMO.\n👉 Vérifie dans ton espace FTMO que tu as bien 4 jours de trading minimum.")
                return
            if not e["fermer"]:
                return
            if e["fermer"].startswith("stop de la semaine"):
                s["semaine"]["stop"] = True
            s["jour"]["stop"] = True
            ok, ko = fermer_tout(state, c)
        eteint = c == "live" and e["fermer"].startswith("perte de ")
        if eteint and not ko:
            s["allume"] = False
        cle = f"{s['semaine' if 'semaine' in e['fermer'] else 'jour']['date']} {e['fermer'][:14]}"
        if ok or ko or s.get("garde_dite") != cle:
            s["garde_dite"] = cle
            send(f"⛔ {m['titre']} : *protection déclenchée* ({e['fermer']}).\n{ok} position(s) fermée(s)"
                 + (f", ⚠️ {ko} pas encore fermée(s), je réessaie au prochain passage" if ko else "") + ".\n"
                 + ("Le compte live est éteint : à toi de le rallumer si tu le veux (💼 Compte live)." if eteint else
                    "Les nouveaux trades reprennent lundi." if "semaine" in e["fermer"] else "Les nouveaux trades sont arrêtés pour aujourd'hui."))
    except DemoError as e:
        s["echecs"] = s.get("echecs", 0) + 1
        print(f"{m['nom']} : surveillance impossible ({e}), échec {s['echecs']}")
        if s["echecs"] == 3:  # un seul message, et seulement si la panne dure
            send(f"⚠️ {m['titre']} : surveillance des limites impossible ({str(e)[:150]}). Vérifie ton compte dans MT5.")


# ── or 5/5 : Confluence 30m et Tendance H1, de 1 à 4 positions ──
CODE_OR = {("confluence", "30m"): "C3", ("tendance", "1h"): "T1"}


def code_or(tf, method):
    """Risque utilisé pour un trade or ; les autres (anciens trades, bouton) prennent celui de Confluence."""
    return CODE_OR.get((method, tf), "C3")


def ref_trade(tid):
    n = tid.split("|")
    if len(n) == 3 and n[1] in MARCHE:
        return f"{'Or' if MARCHE[n[1]] == 'or' else 'Nasdaq'} · {NOMS_STRAT[n[1]]} du {hhmm(pd.Timestamp(n[-1]))}"
    return f"{n[0]} · {METHOD_LABEL.get(n[1], 'Confluence Pro') if len(n) == 3 else 'Confluence Pro'} du {hhmm(pd.Timestamp(n[-1]))}"


def fait(c, tid):
    if not DEMO["state"]:
        return False
    m = moteur_state(DEMO["state"])
    sig = m["sig"].get(tid)
    if sig:
        p = m["pos"][c].get(sig["code"])
        return bool(p and p["sid"] == sig["sid"]) or any(t["compte"] == c and t.get("sid") == sig["sid"] for t in m["trades"][-200:])
    return tid in cstate(DEMO["state"], c)["trades"]


def plan_or(cfg, state, c, t, tf, info, spec, bid, ask):
    """Ce que le compte prendrait maintenant : (positions, lot, perte au SL, raison du refus ou '')."""
    d, sg = cconf(cfg, c), t["dir"]
    prix = ask if sg == 1 else bid
    dist = (prix - t["stop"]) * sg
    if dist <= 0:
        return 0, 0.0, 0.0, f"le prix ({px(prix)}) est déjà au-delà du SL"
    if (t["tp1"] - prix) * sg <= 0 or (prix - t["entry"]) * sg > d["ecart_max_r"] * t["risk"]:
        return 0, 0.0, 0.0, f"le prix ({px(prix)}) est déjà parti vers le TP1"
    n, lot, perte = taille(cfg, state, c, code_or(tf, method_of(t)), dist, "or", spec, info, ask - bid, int(d["positions"]))
    if not n:
        return 0, 0.0, perte, f"SL trop loin : le plus petit lot perdrait {argent(perte, info)}"
    return n, lot, perte, refus_limites(cfg, state, c, info, perte)


def executer(cfg, state, c, tid, mode):
    """Passe le trade or `tid` sur un compte, seulement si ses limites restent respectées. Retourne le message Telegram."""
    m, d, s = COMPTES[c], cconf(cfg, c), cstate(state, c)
    if tid.startswith("TEST"):
        return f"🧪 Bouton {m['icone']} {m['nom']} OK : test, aucun ordre passé.\n\n" + statut(cfg, state, c)
    if not compte_on(cfg, c):
        return AIDE_LIVE if c == "live" else f"⚠️ {m['titre']} : compte non relié."
    if not compte_actif(cfg, state, c):
        return "💼 *Compte live éteint* : aucun ordre passé. Appuie sur « 💼 Compte live » puis « Activer »."
    if tid.split("|")[1] in MARCHE:
        return executer_meca(cfg, state, c, tid)
    ref, trades = ref_trade(tid), s["trades"]
    if tid in trades:
        return f"ℹ️ {m['titre']} · {ref} : déjà exécuté."
    st = state.get("suivis", {}).get(tid)
    if not st:
        return f"🚫 {m['titre']} · {ref} : trade terminé ou introuvable."
    t = _trade_from_json(st["trade"])
    if t["hit1"]:
        return f"🚫 {m['titre']} · {ref} : TP1 déjà touché, trop tard."
    if pd.Timestamp.now(tz="UTC") - t["opened"] > pd.Timedelta(minutes=d["age_max_minutes"]):
        return f"🚫 {m['titre']} · {ref} : signal trop vieux."
    pos, lot, prix, sg = [], 0.0, 0.0, t["dir"]
    chiffres, sl = 2, t["stop"]
    try:
        with compte_env(c):
            info = lire_compte(c)
            sym, spec = fiche(state, c, "or")
            bid, ask = cotation(sym)
            prix, chiffres = ask if sg == 1 else bid, int(spec.get("digits") or 2)
            sl = round(t["stop"], chiffres)
            tag = f"{m['tag']}{zlib.crc32(tid.encode()):08x}"
            if any(tag in p["comment"] for p in _positions()):
                return f"ℹ️ {m['titre']} · {ref} : déjà ouvert."
            n, lot, perte, why = plan_or(cfg, state, c, t, st["tf"], info, spec, bid, ask)
            if why:
                return f"⛔ {m['titre']} · {ref} non pris : {why}."
            tps = [t["tp1"], t["tp2"], t["tp3"] if t.get("has_tp3", True) else t["tp2"], t["entry"] + sg * float(d["tp4_r"]) * t["risk"]][:n]
            for k, tp in enumerate(tps):
                tp = round(tp, chiffres)
                pid, _ = ordre(sym, sg, lot, sl, tp, f"{tag} {k + 1}/{n}", f"{tag}-{k + 1}-{n}")
                pos.append(dict(id=pid, tp=tp, **({"sl_apres_tp3": round(t["tp2"], chiffres)} if k == 3 else {})))
    except DemoError as e:
        if pos:
            trades[tid] = dict(mode=mode, t=pd.Timestamp.now(tz="UTC").isoformat(), dir=sg, lots=lot, price=prix, positions=pos, digits=chiffres, sl=sl,
                               vp=valeur_point(spec, info))
        return f"⚠️ {m['titre']} · {ref} : {str(e)[:200]}" + (f" ({len(pos)} position(s) passée(s) avant l'erreur)" if pos else " · vérifie ton compte")
    trades[tid] = dict(mode=mode, t=pd.Timestamp.now(tz="UTC").isoformat(), dir=sg, lots=lot, price=prix, sym=sym, positions=pos, digits=chiffres, sl=sl,
                       vp=valeur_point(spec, info))
    return "\n".join([
        f"{m['icone']} *Exécuté sur {m['nom']}* · {'automatique' if mode == 'auto' else 'depuis le bouton'}",
        f"{'🟢 BUY' if sg == 1 else '🔴 SELL'} {sym.replace('_', ' ')} · {n} × {lot_txt(lot)} lot à {px(prix)}",
        f"✋ SL : {pxr(sl)} · 🎯 TP : " + " / ".join(pxr(p["tp"]) for p in pos),
        f"Risque au SL : {argent(perte, info)} · solde {argent(info['solde'], info)}", f"_{ref}_"])


AUTO_BLOCKED = ("NUIT", "NEWS", "RISQUE", "TM", "STOP")  # nuit, annonce ou risque : jamais en automatique


def executer_auto(cfg, state, tid, t, dec):
    """Trade or qui vient d'être enregistré : exécuté sur tous les comptes actifs si 5/5 (ou note Claude dans `auto_niveaux`)."""
    if dec in AUTO_BLOCKED:
        return
    votes = sum(bool(v) for v in (t.get("votes") or []))
    for c in COMPTES:
        d = cconf(cfg, c)
        if compte_actif(cfg, state, c) and d["auto"] and (votes >= int(d["auto_votes"]) or dec in d["auto_niveaux"]):
            try:
                msg = executer(cfg, state, c, tid, "auto")
            except Exception as e:  # noqa: BLE001
                msg = f"⚠️ {COMPTES[c]['titre']} : exécution impossible ({str(e)[:150]}). Vérifie ton compte."
            print(f"{c} : " + msg.replace("*", "").split("\n")[0])
            send(msg)


def suivre(cfg, state, tid, ev):
    """Même suivi que le bot sur chaque compte : break-even après TP1, SL au TP1 après TP2, fermeture à la fin du trade."""
    for c in COMPTES:
        tr = cstate(state, c)["trades"].get(tid)
        if not tr or tr.get("fini") or not compte_on(cfg, c):
            continue
        nom = f"{COMPTES[c]['icone']} {COMPTES[c]['nom']}"
        try:
            with compte_env(c):
                lire_compte(c)
                ouvertes = {p["id"]: p for p in _positions()}
                miennes = [p for p in tr["positions"] if p["id"] in ouvertes]
                if ev["type"] in ("tp1", "tp2") and ev.get("new_stop"):
                    sl, ok = round(ev["new_stop"][0], tr.get("digits", 2)), 0
                    for p in miennes:
                        try:
                            deplacer_sl(p["id"], sl, p["tp"])
                            ok += 1
                        except DemoError as e:
                            print(f"{c} : {e}")
                    if miennes:
                        send(f"{nom} : SL déplacé à {pxr(sl)} sur {ok} position(s) encore ouverte(s)."
                             + (f" ⚠️ {len(miennes) - ok} refusée(s) : vérifie dans MT5." if ok < len(miennes) else ""))
                elif ev["type"] == "exit":
                    if ev.get("kind") == "tp3":  # la 4e position continue vers TP4, SL au TP2 ; si refusé, elle est fermée comme les autres
                        for p in [p for p in miennes if p.get("sl_apres_tp3")]:
                            try:
                                deplacer_sl(p["id"], p["sl_apres_tp3"], p["tp"])
                                miennes.remove(p)
                                send(f"{nom} : TP3 touché, la 4e position continue vers {pxr(p['tp'])} (SL à {pxr(p['sl_apres_tp3'])}).")
                            except DemoError as e:
                                print(f"{c} : 4e position non gardée ({e})")
                    ok = 0
                    for p in miennes:
                        try:
                            fermer(p["id"], ouvertes[p["id"]]["volume"])
                            ok += 1
                        except DemoError as e:
                            print(f"{c} : {e}")
                    tr["fini"] = True
                    if miennes:
                        send(f"{nom} : trade terminé pour le bot, {ok} position(s) fermée(s)."
                             + (f" ⚠️ {len(miennes) - ok} non fermée(s) : elles gardent leur SL et leur TP." if ok < len(miennes) else ""))
        except DemoError as e:
            print(f"{c} : suivi impossible ({e})")
            if ev["type"] in ("tp1", "tp2") and ev.get("new_stop"):
                send(f"⚠️ {nom} : SL non déplacé ({str(e)[:100]}). Mets-le à {pxr(ev['new_stop'][0])} dans MT5.")


# ── compte live : boutons d'activation ──
AIDE_LIVE = "\n".join([
    "💼 *Compte live : pas encore relié*", "",
    "1️⃣ Va sur brokersocket.com → Accounts → Connect account → MT5, compte personnel.",
    "2️⃣ Tape toi-même le serveur, le numéro et le mot de passe de ton compte PU Prime. Ne les envoie jamais ici ni à Claude.",
    "3️⃣ Page « API key » de Brokersocket : copie l'identifiant de ce compte (il commence par acc\\_).",
    "4️⃣ GitHub → dépôt du bot → Settings → Secrets and variables → Actions → New repository secret : nom LIVE\\_ACCOUNT\\_ID, valeur : l'identifiant.",
    "5️⃣ Attends 5 minutes, appuie sur 💼 Compte live, vérifie le solde, puis « Activer ».", "",
    "Tant que tu n'as pas activé, le bot ne passe aucun ordre sur ce compte."])


def bouton(texte, data):
    return [{"text": texte, "callback_data": data}]


def live_message(cfg, state):
    """(texte, boutons) de « 💼 Compte live »."""
    if not compte_on(cfg, "live"):
        return AIDE_LIVE, None
    on = live_allume(state)
    try:
        with compte_env("live"):
            info = lire_compte("live")
            lignes = [f"Serveur : {info['serveur']} · levier 1:{info['levier']}",
                      f"Devise : {info['devise']}" + (" (compte Cent : 100 = 1 $)" if est_cent(info) else " (compte standard)")]
            for marche, codes in (("or", ("C3", "T1")), ("nas", ("RP", "R4", "ST"))):
                sym, spec = fiche(state, "live", marche)
                vp, mini = valeur_point(spec, info), float(spec.get("volume_min") or 0.01)
                r = [f"{NOMS_STRAT[k]} {argent(cconf(cfg, 'live')['risques'].get(k, 0) / 100 * info['solde'], info)}" for k in codes]
                lignes.append(f"• {sym.replace('_', ' ')} : 1 lot gagne ou perd {argent(vp, info)} par {'$' if marche == 'or' else 'point'} de mouvement"
                              f"\n   risque par signal : " + " · ".join(r))
                if marche == "or" and taille(cfg, state, "live", "C3", 26, marche, spec, info)[0] < 1:  # 26 $ : SL habituel de Confluence 30m
                    lignes.append(f"   ⚠️ Solde trop petit pour l'or : avec un SL de 26 $, le plus petit lot perd {argent(vp * mini * 26, info)}. "
                                  "Un compte *Cent* règle ce problème.")
    except DemoError as e:
        return f"⚠️ 💼 *Compte live* : {str(e)[:250]}", {"inline_keyboard": [bouton("⏸ Éteindre", "l|off")]} if on else None
    txt = statut(cfg, state, "live") + "\n\n" + "\n".join(lignes)
    if on:
        return txt, {"inline_keyboard": [bouton("⏸ Éteindre (garder les positions)", "l|off"), bouton("🛑 Éteindre et tout fermer", "l|stop")]}
    return txt + "\n\n_Éteint : aucun ordre ne part._", {"inline_keyboard": [bouton("▶️ Activer le compte live", "l|on")]}


def live_action(cfg, state, action):
    """Boutons du compte live. L'activation demande toujours une 2e confirmation, valable 10 minutes."""
    s, now = cstate(state, "live"), time.time()
    if action in ("on", "oui") and not compte_on(cfg, "live"):
        return AIDE_LIVE, None
    if action == "on":
        s["demande"] = now
        d = cconf(cfg, "live")
        return "\n".join(["⚠️ *Argent réel : tu confirmes ?*", "",
                          "Le bot passera tout seul, sur ton vrai compte, les trades or 5/5 et les stratégies Nasdaq choisies.",
                          f"Arrêts : -{d['stop_jour']:g} % sur la journée, -{d['stop_semaine']:g} % sur la semaine, -{d['arret_total']:g} % depuis le plus haut.",
                          "Ces arrêts limitent les pertes, ils ne les empêchent pas : un gap peut faire perdre plus que le SL.",
                          "N'y laisse que de l'argent que tu peux perdre en entier."]), {
            "inline_keyboard": [bouton("✅ Oui, activer", "l|oui"), bouton("❌ Annuler", "l|non")]}
    if action == "oui":
        if now - float(s.get("demande") or 0) > 600:
            return "⏱️ Confirmation trop ancienne : rouvre « 💼 Compte live ».", None
        s.pop("demande", None)
        try:
            with compte_env("live"):
                info = lire_compte("live")
        except DemoError as e:
            return f"⚠️ Activation impossible : {str(e)[:250]}", None
        for k in ("jour", "semaine", "sommet"):
            s.pop(k, None)
        s.update(allume=True, empreinte=empreinte("live"), depuis=pd.Timestamp.now(tz=PARIS).strftime("%d/%m/%Y %H:%M"), depart=info["solde"])
        reperes(cfg, state, "live", info)
        return f"▶️ *Compte live activé* · solde {argent(info['solde'], info)}\nLe prochain signal valable sera pris automatiquement.", None
    if action == "off":
        s["allume"] = False
        return "⏸ *Compte live éteint* : aucun nouveau trade. Les positions ouvertes gardent leur SL, et le bot les ferme comme prévu.", None
    if action == "stop":
        s["allume"] = False
        try:
            with compte_env("live"):
                ok, ko = fermer_tout(state, "live")
        except DemoError as e:
            return f"⏸ Compte live éteint, mais ⚠️ fermeture impossible ({str(e)[:150]}) : ferme tes positions dans MT5.", None
        return f"🛑 *Compte live éteint* · {ok} position(s) fermée(s)" + (f" · ⚠️ {ko} non fermée(s) : ferme-les dans MT5" if ko else ""), None
    s.pop("demande", None)
    return "❌ Annulé : le compte live reste éteint.", None


def controle_live(cfg, state):
    """Sécurité : si le gain affiché par le broker ne correspond pas au calcul du lot, tout est fermé et le live s'éteint."""
    if not live_allume(state) or not compte_on(cfg, "live") or cstate(state, "live").get("lot_verifie") == empreinte("live"):
        return
    with compte_env("live"):
        info = lire_compte("live")
        for p in _positions():
            if not p["comment"].startswith("LV") or p["profit"] is None or not p["prix"]:
                continue
            ecart = (float(p["prix"]) - float(p["openPrice"])) * (1 if "BUY" in p["type"] else -1)
            if abs(ecart) < 0.0004 * float(p["openPrice"]):
                continue  # mouvement trop petit pour comparer
            prevu = ecart * p["volume"] * valeur_point(bs_call("GET", f"/symbols/{urllib.parse.quote(p['symbol'])}") or {}, info)
            if abs(prevu) < 3 * (0.01 if not est_cent(info) else 1):
                continue
            if not 0.6 < float(p["profit"]) / prevu < 1.6:
                cstate(state, "live")["allume"] = False
                ok, ko = fermer_tout(state, "live")
                send(f"🛑 *Compte live éteint par sécurité* : le broker affiche {argent(p['profit'], info, True)} là où le bot calcule {argent(prevu, info, True)}.\n"
                     f"{ok} position(s) fermée(s)" + (f", ⚠️ {ko} à fermer dans MT5" if ko else "") + ". Envoie ce message à Claude.")
                return
            cstate(state, "live")["lot_verifie"] = empreinte("live")
            return


def statut(cfg, state, c):
    """Réponse à /demo, /ftmo et /live."""
    m, d = COMPTES[c], cconf(cfg, c)
    if not compte_on(cfg, c):
        return AIDE_LIVE if c == "live" else f"{m['titre']} : *désactivé* (bloc comptes de config.json et secret {m['env'][0]})".replace("_", "\\_") + "."
    try:
        with compte_env(c):
            info = lire_compte(c)
            pos = _positions()
    except DemoError as e:
        return f"⚠️ {m['titre']} : {str(e)[:250]}"
    etat = "" if c != "live" else (" · ▶️ ACTIF" if live_allume(state) else " · ⏸ ÉTEINT")
    out = [f"{m['titre']}{etat}", f"Solde *{argent(info['solde'], info)}* · équité {argent(info['equite'], info)}"]
    if c != "demo" and (c == "ftmo" or live_allume(state)):
        e = etat_limites(cfg, state, c, info)
        if c == "ftmo":
            reste = float(d["objectif"]) - info["solde"]
            out.append(f"🎯 Objectif {argent(d['objectif'])}" + (f" · il manque {argent(reste)}" if reste > 0 else " · ✅ atteint"))
            out.append(f"Perte du jour : {argent(max(e['jour'], 0))} / {argent(d['stop_jour'])} · semaine : {argent(max(e['semaine'], 0))} / {argent(d['stop_semaine'])}")
        else:
            out.append(f"Perte du jour : {max(e['pj'], 0):.1f} % / {d['stop_jour']:g} % · semaine : {max(e['ps'], 0):.1f} % / {d['stop_semaine']:g} %")
        if e["stop"] or e["fermer"]:
            out.append(f"⛔ Nouveaux trades arrêtés : {e['fermer'] or e['stop']}")
    out += res_lignes(cfg, c, info)
    bot_ = [p for p in pos if p["comment"].startswith(m["tag"])]
    out.append(f"Positions ouvertes : {len(pos)}" + (f" (dont {len(pos) - len(bot_)} à la main)" if len(pos) > len(bot_) else ""))
    for p in pos[:12]:
        out.append(f"• {'🟢 BUY' if 'BUY' in p['type'] else '🔴 SELL'} {str(p['symbol']).replace('_', ' ')} {p['volume']:g} · {RES_NOMS.get(res_type(p['comment']), '?')} · "
                   + (argent(p["profit"], info, True) if p["profit"] is not None else "-"))
    if len(pos) > 12:
        out.append(f"… et {len(pos) - 12} autres")
    return "\n".join(out)


# ───────────────────────────── moteur des stratégies mécaniques (or et Nasdaq) ─────────────────────────────
# Les règles sont dans strategies.py : le backtest et le bot utilisent exactement les mêmes. Ici : lecture des bougies chez le broker,
# ordres, suivi et messages. Heure serveur MT5 = New York + 7 h. Aucune entrée avant 8h (Paris).
# Les accords /5 et la note de Claude sont affichés pour information : au test, ils ne trient pas mieux ces stratégies.
NOMS_STRAT = {"C3": "Confluence 30m", "T1": "Tendance 1h", "NC": "Confluence 1h", **{k: v["nom"] for k, v in strategies.CATALOGUE.items()}}
MARCHE = {"NC": "nas", **{k: v["marche"] for k, v in strategies.CATALOGUE.items()}}
TF_STRAT = {"NC": "H1", **{k: v["tf"] for k, v in strategies.CATALOGUE.items()}}
TITRE_MARCHE = {"or": "OR (XAUUSD)", "nas": "NASDAQ (US100)"}
TOLERANCE_MIN = 9      # une décision plus vieille que ça n'ouvre plus de trade
ESSAIS_MIN = 10        # durée des nouveaux essais d'un ordre dont l'issue est inconnue
# Test 21/12/2021 - 21/12/2026, frais compris, entrée 2 min après la bougie : (trades, % gagnants, résultat moyen en R)
STATS_STRAT = {
    "C3": (498, 55, 0.2), "T1": (384, 56, 0.18), "BK": (1419, 50, 0.04), "DO": (399, 55, 0.03), "HB": (926, 51, 0.03),
    "EM": (397, 23, 0.12), "M2": (327, 15, 0.16), "RE": (172, 47, 0.32), "S4": (131, 42, 0.14), "NC": (316, 51, 0.04),
    "RP": (198, 64, 0.11), "O5": (1941, 36, 0.05), "OH": (1052, 54, 0.03), "RN": (1861, 34, 0.05), "ST": (2576, 34, 0.05),
    "IC": (3038, 31, 0.06), "CC": (692, 37, 0.06), "MM": (1281, 20, 0.05), "DN": (327, 56, 0.01), "ZN": (972, 43, 0.01),
    "R4": (656, 27, 0.2), "IB": (285, 45, 0.08)}
SORTIES = {
    "RP": "à 8h, après une clôture journalière dans la moitié haute de la bougie", "ST": "quand le Supertrend se retourne (le SL suit la ligne)",
    "R4": "vers 22h05 (Paris)", "NC": "TP1 à TP4 (1R à 4R), SL à l'entrée après TP1"}
REGLE_STRAT = {
    "RP": "achat d'un repli : la veille a clôturé dans les 20 % les plus bas de sa bougie. Trade de retour, souvent contre la tendance courte : "
          "c'est normal que plusieurs votes de tendance soient contre lui.",
    "ST": "suivi de tendance court : le Supertrend (10, 3) vient de se retourner en 15 minutes. Un trade sur trois gagne, les gains viennent des longues tendances.",
    "R4": "cassure de compression : la dernière bougie 4h était la plus étroite des 7 dernières et le prix en sort. SL de l'autre côté de cette bougie, "
          "sortie le soir. Un trade sur quatre gagne, mais bien plus que ce qu'il perd."}


def moteur_state(state):
    m = state.setdefault("moteur", {})
    for k, v in (("vu", {}), ("virt", {}), ("jour", {}), ("cle", {}), ("attente", []), ("trades", []), ("pos", {}), ("sig", {})):
        m.setdefault(k, v)
    for c in COMPTES:
        m["pos"].setdefault(c, {})
    return m


def server_now(now):
    return now.tz_convert(NY).tz_localize(None) + pd.Timedelta(hours=7)


def bars(sym, tf, count):
    """Bougies du broker, index = heure serveur (sans fuseau). La dernière peut être en formation."""
    rows = bs_call("GET", f"/symbols/{urllib.parse.quote(sym)}/bars?timeframe={tf}&count={count}") or []
    if not rows:
        raise DemoError(f"bougies {tf} {sym} indisponibles")
    df = pd.DataFrame({k: [float(r[c]) for r in rows] for k, c in
                       (("Open", "open"), ("High", "high"), ("Low", "low"), ("Close", "close"), ("Volume", "tick_volume"))},
                      index=pd.to_datetime([int(r["time"]) for r in rows], unit="s"))
    return df[~df.index.duplicated(keep="last")].sort_index()


class Bougies(dict):
    """Bougies d'un marché, lues à la demande, préparées comme dans le test :
    bougies terminées seulement ; journées du Nasdaq arrêtées à 16h15 de New York (23h15 serveur)."""

    def __init__(self, sym, marche, srv):
        super().__init__()
        self.sym, self.marche, self.srv = sym, marche, srv

    def __missing__(self, tf):
        duree = pd.Timedelta(minutes=1 if tf == "M1" else strategies.DUREE[tf])
        d = bars(self.sym, tf, 400 if tf == "D1" else 1000)
        if tf == "M5":
            self.derniere = d.index[-1]
        if tf == "D1":
            d = d[(d.index.day_of_week < 5) & (d.index <= self.srv)]
            if self.marche == "nas":
                m5 = self["M5"]
                g = m5.groupby(m5.index.normalize())
                for j, w in g:  # journées entières connues en 5 minutes
                    if j in d.index and j < self.srv.normalize() and len(w) >= 200 and w.index[0].hour <= 1:
                        d.loc[j, ["High", "Low", "Close"]] = [w["High"].max(), w["Low"].min(), w["Close"].iloc[-1]]
        else:
            d = d[d.index + duree <= self.srv]
            if self.marche == "nas" and tf in ("M1", "M5", "M15", "M30"):
                d = d[d.index.hour * 60 + d.index.minute < 1395]
        self[tf] = d
        return d


def utc_de_serveur(df):
    z = df.copy()
    z.index = (z.index - pd.Timedelta(hours=7)).tz_localize(NY, ambiguous="NaT", nonexistent="NaT").tz_convert("UTC")
    return z[z.index.notna()]


def cadre_nas(B):
    h1 = utc_de_serveur(B["H1"])
    h1["Volume"] = 0.0  # au test, le Nasdaq n'avait pas de volume : le critère « volume » est neutre
    return h1, build_cadre(h1, d1=B["D1"])


def table_nc(cfg, B):
    """Confluence Pro 1h sur le Nasdaq, 5/5 seulement : même calcul que pour l'or."""
    h1, cadre = cadre_nas(B)
    x = compute(h1, cfg, HTF["1h"], cadre)
    t = B["H1"].index[-1] + pd.Timedelta(hours=1)
    vendredi_soir = t.day_of_week == 4 and t.hour >= 22  # 15h à New York
    row, sg = x.iloc[-1], signal_of(x.iloc[-1], "confluence")
    tr = make_trade(row, h1["Close"].iloc[-1], h1.index[-1], sg, "confluence", cfg) if sg else None
    ok = tr is not None and sum(tr["votes"]) == 5 and not vendredi_soir
    return pd.DataFrame(dict(sig=[sg if ok else 0], sl=[tr["sl0"] if ok else np.nan], tp=[np.nan], xl=[False], xs=[False], tr=[np.nan]), index=[t])


def etiquette(c, code, sig):
    """Commentaire MT5 de la position : compte, stratégie, moment du signal, sens."""
    return f"{COMPTES[c]['tag']}M-{code} {sig['sid'].split('|')[1]} {'A' if sig['dir'] == 1 else 'V'}"


def ouvrir(cfg, state, c, sig):
    """Passe un signal sur un compte. Retourne la ligne du message. Lève DemoError si l'issue d'un ordre n'est pas connue."""
    m, code, sg, marche = moteur_state(state), sig["code"], sig["dir"], MARCHE[sig["code"]]
    titre = COMPTES[c]["titre"]
    if m["pos"][c].get(code):
        return f"{titre} : non pris, un trade de cette stratégie est déjà ouvert"
    tag = etiquette(c, code, sig)
    with compte_env(c):
        info = lire_compte(c)
        sym, spec = fiche(state, c, marche)
        ch, vp = int(spec.get("digits") or 2), valeur_point(spec, info)
        deja = {p["comment"]: p for p in _positions() if p["comment"].startswith(tag)}
        bid, ask = cotation(sym)
        if abs(bid / sig["prix"] - 1) > 0.01:
            raise DemoError(f"prix {sym} trop différent du signal ({bid:.0f} contre {sig['prix']:.0f})")
        n, lot, perte = taille(cfg, state, c, code, sig["dist"], marche, spec, info, ask - bid, int(cconf(cfg, c)["positions"]) if code == "NC" else 1,
                               bool(sig.get("bouton")))
        plan = sig.setdefault("plan", {}).get(c)  # après un ordre incertain : même nombre et même lot, donc même clé et même ordre
        if plan:
            n, lot = plan
        elif not deja:
            if not n:
                return f"{titre} · {argent(info['solde'], info)} : non pris, le plus petit lot perdrait {argent(perte, info)}"
            why = refus_limites(cfg, state, c, info, perte)
            if why:
                return f"{titre} · {argent(info['solde'], info)} : ⛔ non pris, {why}"
        sig["plan"][c] = [n, lot]
        sl = round(bid - sig["dist"] if sg == 1 else ask + sig["dist"], ch)
        base, ids, total, prix = (bid if sg == 1 else ask), [], 0.0, 0.0
        for k in range(max(n, 1)):
            nom = tag + (str(k + 1) if code == "NC" else "")
            tp = base + sg * (k + 1) * sig["dist"] if code == "NC" else base + sg * sig["tp"] if sig.get("tp") else None
            tp = round(tp, ch) if tp else None
            p = deja.get(nom)
            if p:
                ids.append(dict(id=p["id"], tp=p["takeProfit"] or None))
                prix, sl, total = float(p["openPrice"]), float(p["stopLoss"] or sl), total + p["volume"]
                continue
            essai = sig.setdefault("essais", {}).setdefault(f"{c}{k}", 1)
            try:
                pid, px_ = ordre(sym, sg, lot, sl, tp, nom, f"{nom}-{essai}".replace(" ", "-"))
            except DemoError as e:
                trouve = next((p for p in _positions() if p["comment"] == nom), None)
                if trouve:
                    pid, px_ = trouve["id"], float(trouve["openPrice"])
                else:
                    if getattr(e, "refus", False):
                        sig["essais"][f"{c}{k}"] = essai + 1  # refus net : nouvelle clé au prochain essai
                    if not ids:
                        raise
                    print(f"{c} {nom} : {e}")
                    break
            ids.append(dict(id=pid, tp=tp))
            total += lot
            prix = px_ or (ask if sg == 1 else bid)
    risque = abs(prix - sl) or sig["dist"]
    m["pos"][c][code] = dict(ids=ids, dir=sg, entree=prix, sl=sl, risque=risque, lot=round(total, 4), vp=vp, cent=est_cent(info), sym=sym,
                             t=sig["t"], jour=sig["jour"], sid=sig["sid"], pas=sig["dist"], base=base)
    sig.setdefault("entree", prix), sig.setdefault("sl", sl)
    return (f"{titre} · {argent(info['solde'], info)}\n   ✅ " + (f"{len(ids)} × " if len(ids) > 1 else "") + f"{lot_txt(total / len(ids))} lot à {pxr(prix)}"
            f" · SL {pxr(sl)} · perte au SL : {argent(risque * total * vp, info)}")


def executer_meca(cfg, state, c, tid):
    """Bouton Démo / FTMO / Live trade sous un signal mécanique : même SL que la stratégie, risque recalculé au prix du moment."""
    m, now, titre = moteur_state(state), pd.Timestamp.now(tz="UTC"), COMPTES[c]["titre"]
    ref, sig = ref_trade(tid), m["sig"].get(tid)
    if fait(c, tid):
        return f"ℹ️ {titre} · {ref} : déjà exécuté."
    v = m["virt"].get(sig["code"]) if sig else None
    if not v or v.get("tid") != tid:
        return f"🚫 {titre} · {ref} : trade terminé, rien n'est exécuté."
    if not spot_open_mask(pd.DatetimeIndex([now]))[0]:
        return f"🚫 {titre} · {ref} : marché fermé."
    code, sg, d = sig["code"], sig["dir"], cconf(cfg, c)
    if now - pd.Timestamp(tid.split("|")[-1]) > pd.Timedelta(minutes=d["age_max_minutes"]):
        return f"🚫 {titre} · {ref} : signal trop vieux."
    if any(a[0] == c and a[2]["sid"] == sig["sid"] for a in m["attente"]):
        return f"⏳ {titre} · {ref} : un ordre est déjà en attente de confirmation."
    prix, err = None, ""
    for src in [k for k in ("demo", "ftmo", "live") if compte_on(cfg, k)]:  # prix du même courtier que le signal, si possible
        try:
            with compte_env(src):
                bid, ask = cotation(fiche(state, src, MARCHE[code])[0])
            prix = ask if sg == 1 else bid
            break
        except DemoError as e:
            err = str(e)
    if prix is None:
        return f"⚠️ {titre} · {ref} : prix illisible ({err[:120]}). Rien n'est exécuté."
    dist = (prix - v["sl"]) * sg
    if dist < 0.5 * v["r"] or dist <= strategies.RISQUE_MIN[MARCHE[code]]:  # SL tout près : le lot deviendrait énorme et le moindre écart coûterait cher
        return f"🚫 {titre} · {ref} : le prix ({px(prix)}) est trop près du SL. Rien n'est exécuté."
    if (prix - v["e"]) * sg > d["ecart_max_r"] * v["r"] or v.get("n"):
        return f"🚫 {titre} · {ref} : le prix ({px(prix)}) est déjà parti, trop tard. Rien n'est exécuté."
    s = dict(code=code, dir=sg, dist=float(dist), tp=float((v["tp"] - prix) * sg) if v.get("tp") else None, prix=float(prix), jour=sig["jour"],
             t=now.isoformat(), sid=sig["sid"], tid=tid, bouton=True)
    try:
        return f"{'🟢 BUY' if sg == 1 else '🔴 SELL'} {ref} · depuis le bouton\n" + ouvrir(cfg, state, c, s)
    except DemoError as e:
        m["attente"].append([c, now.isoformat(), json.loads(json.dumps(s))])
        return f"{titre} · {ref} : ⚠️ {str(e)[:150]} · je réessaie au prochain passage"


def resultat_reel(ids, depuis):
    """(gain net, dernier prix de sortie) d'après l'historique du broker, ou None s'il n'est pas encore lisible."""
    try:
        t0 = int(pd.Timestamp(depuis).timestamp())
        rows = bs_call("GET", f"/history/deals?from={t0 - 86400}&to={int(time.time()) + 2 * 86400}") or []
    except DemoError as e:
        print(f"Historique illisible ({e})")
        return None
    mien = [d for d in rows if str(d.get("position")) in ids]
    sorties = [d for d in mien if d.get("entry") in ("out", "out_by", "inout")]
    if {str(d.get("position")) for d in sorties} != set(ids):
        return None
    return sum(float(d.get(k) or 0) for d in mien for k in ("profit", "commission", "swap", "fee")), float(sorties[-1].get("price") or 0)


def terminer(state, c, code, prix, why):
    """Trade fini sur un compte : enregistre le résultat et retourne la ligne du message."""
    m = moteur_state(state)
    pos = m["pos"][c].pop(code)
    ids = [x["id"] for x in pos["ids"]]
    reel = resultat_reel(ids, pos["t"])
    net, sortie = reel if reel else ((prix - pos["entree"]) * pos["dir"] * pos["lot"] * pos["vp"], prix)
    if any(i in (cstate(state, c).get("proteges") or []) for i in ids):
        why = "protection du compte"
    r = net / max(pos["risque"] * pos["lot"] * pos["vp"], 1e-9)
    m["trades"] = (m["trades"] + [dict(compte=c, code=code, sid=pos["sid"], id=ids[0], ids=ids, dir=pos["dir"], entree=pos["entree"], sl=pos.get("sl0", pos["sl"]), risque=pos["risque"], lot=pos["lot"],
                                       contrat=pos["vp"], sortie=sortie, net=round(net, 2), r=round(r, 3), raison=why, t=pos["t"], note=pos.get("note"),
                                       fin=pd.Timestamp.now(tz="UTC").isoformat())])[-900:]
    info = dict(devise="USC" if pos.get("cent") else "USD")
    return (f"{'✅' if net > 0 else '❌'} {COMPTES[c]['titre']} : *{argent(net, info, True)}* ({rtxt(r)}) · {pxr(pos['entree'])} → {pxr(sortie)} · {why}"
            + ("" if reel else " _(estimé)_")), net


def gerer(state, c, code, pos, lignes, fin, srv, src_bid):
    """Suit la position d'un compte : fermée chez le broker, sortie prévue, stop suiveur. Retourne la ligne de fin, ou None."""
    sg = pos["dir"]
    with compte_env(c):
        ouvertes = {p["id"]: p for p in _positions()}
        vivantes = [x for x in pos["ids"] if x["id"] in ouvertes]
        bid, ask = cotation(pos["sym"])
        ici = bid if sg == 1 else ask
        if not vivantes:
            reel = resultat_reel([x["id"] for x in pos["ids"]], pos["t"])
            p_ = reel[1] if reel else pos["sl"]
            marge = 0.0006 * p_
            why = ("SL touché" if (p_ - pos["entree"]) * sg <= 0 else "SL suiveur touché") if abs(p_ - pos["sl"]) <= marge else \
                "TP touché" if any(x["tp"] and abs(p_ - x["tp"]) <= marge for x in pos["ids"]) else "position fermée hors du bot" if reel else "SL touché"
            return terminer(state, c, code, p_, why)
        sortir, sl = fin, None
        for r in lignes.itertuples():
            if r.xl if sg == 1 else r.xs:
                sortir = sortir or "sortie prévue par la stratégie"
            elif r.tr == r.tr:
                sl = r.tr
        if code == "NC" and len(vivantes) < len(pos["ids"]) and not sortir:  # TP1 touché : SL à l'entrée, puis au TP précédent
            sl = pos["base"] + sg * (len(pos["ids"]) - len(vivantes) - 1) * pos["pas"] + (src_bid - bid)
        if sl is not None and not sortir:
            sl = round(sl - (src_bid - bid), 2)  # niveau du compte source ramené au prix de ce broker
            if (sl - pos["sl"]) * sg > 0.0001 * abs(sl) or (sl - pos["sl"]) * sg > 0 and code == "NC":
                if (ici - sl) * sg <= 0:
                    sortir = "SL suiveur touché"
                else:
                    pos.setdefault("sl0", pos["sl"])
                    for x in vivantes:
                        deplacer_sl(x["id"], sl, x["tp"])
                    pos["sl"] = sl
        if not sortir:
            return None
        prix = ici
        for x in vivantes:
            prix = fermer(x["id"], ouvertes[x["id"]]["volume"]) or prix
        reste = {p["id"] for p in _positions()}
        if any(x["id"] in reste for x in vivantes):
            raise DemoError(f"position {code} pas encore fermée")
        return terminer(state, c, code, prix, sortir)


def virtuel(m, code, B, lignes, fin, srv, prix):
    """Trade « théorique » de la stratégie, comme au test : tant qu'il est ouvert, elle ne donne pas de nouveau signal.
    À la fin, retourne (résultat en R avec 1 position, avec 3 positions, fiche du trade) ; sinon None."""
    v = m["virt"].get(code)
    if not v:
        return None
    sg, vu = v["dir"], pd.Timestamp(v["vu"])
    b = B["M1"] if B["M1"].index[0] <= vu + pd.Timedelta(minutes=2) else B["M5"]
    b = b[b.index > vu]
    fini, fin_a = bool(fin), prix
    for r in b.itertuples():
        bas, haut = (r.Low, r.High) if sg == 1 else (r.High, r.Low)
        if (bas - v["sl"]) * sg <= 0:
            fini, fin_a = True, v["sl"]
            break
        if v.get("tp") and (haut - v["tp"]) * sg >= 0:
            fini, fin_a = True, v["tp"]
            break
        if code == "NC":
            while v["n"] < 4 and (haut - (v["e"] + sg * (v["n"] + 1) * v["r"])) * sg >= 0:
                v["n"] += 1
                v["sl"] = v["e"] + sg * (v["n"] - 1) * v["r"]
            if v["n"] == 4:
                fini = True
                break
    if len(b):
        v["vu"] = str(b.index[-1])
    for r in lignes.itertuples():
        if r.Index <= pd.Timestamp(v["ts"]):
            continue
        if r.xl if sg == 1 else r.xs:
            fini = True
        elif r.tr == r.tr and (r.tr - v["sl"]) * sg > 0:
            v["sl"] = r.tr
    if (prix - v["sl"]) * sg <= 0:
        fini = True
    if not fini:
        return None
    del m["virt"][code]
    x = (fin_a - v["e"]) * sg / v["r"]
    par = [k + 1 if k < v["n"] else x for k in range(3)] if code == "NC" else [x] * 3
    return par[0], sum(par), v


def mon_resultat(state, code, fini, now):
    """Trade mécanique terminé : gardé pour tes R (/r), et ton résultat envoyé si tu avais répondu 1 ou 3 positions."""
    if not fini or not fini[2].get("tid"):
        return
    r1, r3, v = fini
    state["journal_meca"] = (state.get("journal_meca", []) + [dict(t=now.isoformat(), week=week_id(now), tid=v["tid"], method=code, r1=round(r1, 4), r3=round(r3, 4))])[-1500:]
    n = state.get("pris", {}).get(v["tid"])
    if n in (1, 3):
        send(f"👤 {ref_trade(v['tid'])} terminé\n*Ton résultat ({PRIS_TXT[n]}) : {rtxt(r1 if n == 1 else r3)}*")


def moteur_marche(cfg, state, marche, codes, comptes, now):
    """Un marché : sorties, puis nouveaux signaux. Retourne la liste des pannes."""
    m, srv, pannes = moteur_state(state), server_now(now), []
    B = src = None
    ordre_src = [c for c in ("demo", "ftmo", "live") if compte_on(cfg, c)]
    for c in ordre_src:  # bougies lues sur la démo ; si elle ne répond pas, sur un autre compte
        try:
            with compte_env(c):
                sym, _ = fiche(state, c, marche)
                B = Bougies(sym, marche, srv)
                B["M5"]
                bid, ask = cotation(sym)
                src = c
            break
        except DemoError as e:
            pannes.append(f"bougies {c} : {e}")
    if src is None:
        raise DemoError(" ; ".join(pannes))
    if (srv - B.derniere).total_seconds() / 60 > 20:
        print(f"Moteur {marche} : pas de bougie récente ({B.derniere}), marché fermé ou jour férié")
        return []
    pannes, jour, minute = [], str(srv.date()), srv.hour * 60 + srv.minute
    heure, signaux, sorties = now.tz_convert(PARIS).hour, [], []
    for code in codes:
        tf = TF_STRAT[code]
        q = strategies.CATALOGUE.get(code, dict(fin=None, maxi=99))
        ouverts = [c for c in COMPTES if m["pos"][c].get(code)]
        attendu = srv.floor(f"{strategies.DUREE[tf]}min")
        vu = pd.Timestamp(m["vu"][code]) if m["vu"].get(code) else attendu - pd.Timedelta(minutes=strategies.DUREE[tf])
        lignes = pd.DataFrame(columns=["sig", "sl", "tp", "xl", "xs", "tr"])
        try:
            with compte_env(src):
                if attendu > vu:
                    tab = table_nc(cfg, B) if code == "NC" else strategies.table(code, B)
                    lignes = tab[(tab.index > vu) & (tab.index <= srv)]
                    if len(lignes):
                        m["vu"][code] = str(lignes.index[-1])
                fin_de = lambda j: "sortie prévue le soir" if q["fin"] and (minute >= q["fin"] or jour != j) else ""
                if m["virt"].get(code):
                    mon_resultat(state, code, virtuel(m, code, B, lignes, fin_de(m["virt"][code]["jour"]), srv, bid if m["virt"][code]["dir"] == 1 else ask), now)
        except Exception as e:  # noqa: BLE001
            pannes.append(f"{NOMS_STRAT[code]} : {e}")
            continue
        for c in ouverts:
            pos = m["pos"][c][code]
            depuis = lignes[lignes.index > pd.Timestamp(pos["sid"].split("|")[2])] if len(lignes) else lignes
            if len(depuis):
                pos["retard"] = (pos.get("retard") or []) + [[str(r.Index), bool(r.xl), bool(r.xs), None if r.tr != r.tr else float(r.tr)] for r in depuis.itertuples()]
            tout = pd.DataFrame([x[1:] for x in pos.get("retard") or []], columns=["xl", "xs", "tr"]).astype({"tr": float})
            try:
                f = gerer(state, c, code, pos, tout, fin_de(pos["jour"]), srv, bid)
                if f:
                    sorties.append((code, pos["dir"], c, f))
                else:
                    pos.pop("retard", None)
            except DemoError as e:  # la décision est gardée dans « retard » et rejouée au prochain passage
                pannes.append(f"suivi {COMPTES[c]['nom']} {NOMS_STRAT[code]} : {e}")
        if not len(lignes) or m["virt"].get(code) or heure < 8 or (q["fin"] and minute >= q["fin"]):
            continue
        r, quand = lignes.iloc[-1], lignes.index[-1]
        sg = int(r["sig"])
        if not sg or (srv - quand).total_seconds() / 60 > TOLERANCE_MIN:
            continue
        cote, prix = "A" if sg == 1 else "V", bid if sg == 1 else ask
        if m["jour"].get(code, {}).get("j") != jour:
            m["jour"][code] = dict(j=jour, A=0, V=0)
        cle = str(r["cle"]) if "cle" in lignes.columns else str(quand)
        if m["jour"][code][cote] >= q["maxi"] or m["cle"].get(f"{code}{cote}") == cle or not r["sl"] == r["sl"]:
            continue
        sl = float(r["sl"]) if r["sl"] > 0 else prix + sg * float(r["sl"])
        dist = (prix - sl) * sg
        tp = None if not r["tp"] == r["tp"] else abs(float(r["tp"]) - prix) if r["tp"] > 0 else -float(r["tp"])
        if dist <= strategies.RISQUE_MIN[marche] or (tp is not None and r["tp"] > 0 and (float(r["tp"]) - prix) * sg <= 0):
            continue
        m["jour"][code][cote] += 1
        m["cle"][f"{code}{cote}"] = cle
        m["virt"][code] = dict(dir=sg, e=prix, sl=sl, r=dist, tp=prix + sg * tp if tp else None, jour=jour, ts=str(quand), vu=str(srv.floor("1min")), n=0)
        sid = f"{code}|{quand:%y%m%d%H%M}|{quand}"
        tid = f"{tf.lower()}|{code}|{utc_de_serveur(pd.DataFrame(index=[quand])).index[0].isoformat()}"
        m["virt"][code]["tid"] = tid
        m["sig"][tid] = dict(code=code, dir=sg, sid=sid, jour=jour)
        m["sig"] = dict(list(m["sig"].items())[-200:])
        signaux.append(dict(tid=tid, code=code, dir=sg, dist=float(dist), tp=tp, prix=float(prix), jour=jour, t=now.isoformat(), sid=sid))
    # ordres : FTMO d'abord, puis live, puis démo
    faits = []
    for s in signaux:
        lignes_c = []
        for c in COMPTES:
            if c in comptes and float(cconf(cfg, c)["risques"].get(s["code"]) or 0) > 0 and cconf(cfg, c)["auto"]:
                try:
                    lignes_c.append((c, ouvrir(cfg, state, c, s)))
                except DemoError as e:
                    lignes_c.append((c, f"{COMPTES[c]['titre']} : ⚠️ {str(e)[:150]} · je réessaie au prochain passage"))
                    m["attente"].append([c, now.isoformat(), json.loads(json.dumps(s))])
        faits.append((s, lignes_c))
    annoncer(cfg, state, marche, B, src, faits, sorties, now)
    return pannes


def reessayer(cfg, state, now):
    """Ordres dont l'issue était inconnue ou refusés : nouvel essai pendant quelques minutes, avec la même clé."""
    m, reste, pannes = moteur_state(state), [], []
    file, m["attente"] = m["attente"], []
    for c, t0, s in file:
        nom = f"{COMPTES[c]['titre']} · {NOMS_STRAT[s['code']]}"
        try:
            with compte_env(c):
                deja = any(p["comment"].startswith(etiquette(c, s["code"], s)) for p in _positions())
            vieux = (now - pd.Timestamp(t0)).total_seconds() > 60 * ESSAIS_MIN or max(s.get("essais", {"": 1}).values()) > 3
            if not deja and (vieux or not compte_actif(cfg, state, c)):
                send(f"⚠️ {nom} : ordre abandonné, rien n'est ouvert.")
                continue
            send(f"🔁 {nom}, nouvel essai\n" + ouvrir(cfg, state, c, s))
        except DemoError as e:
            pannes.append(f"ordre {COMPTES[c]['nom']} : {e}")
            if (now - pd.Timestamp(t0)).total_seconds() > 3600:
                send(f"⚠️ {nom} : je n'arrive pas à savoir si l'ordre est passé. Vérifie dans MT5 et ferme-le à la main s'il est ouvert.")
            else:
                reste.append([c, t0, s])
    m["attente"] = reste + m["attente"]
    return pannes


def important(cfg, state, code):
    """Vrai si la stratégie est jouée sur FTMO ou sur le live : message complet, avec sonnerie."""
    return any(compte_actif(cfg, state, c) and float(cconf(cfg, c)["risques"].get(code) or 0) > 0 for c in ("ftmo", "live"))


def annoncer(cfg, state, marche, B, src, faits, sorties, now):
    """Messages Telegram : complets pour FTMO et live ; une seule liste courte et sans sonnerie pour la démo."""
    petits, groupes = [], {}
    for code, sg, c, (ligne, net) in sorties:
        groupes.setdefault((code, sg), []).append((c, ligne, net))
    for (code, sg), ls in groupes.items():
        if any(c != "demo" for c, _, _ in ls):
            send(f"🏁 *{'Or' if marche == 'or' else 'Nasdaq'} · {NOMS_STRAT[code]}* ({'achat' if sg == 1 else 'vente'}) terminé\n" + "\n".join(x[1] for x in ls))
        else:
            petits.append(f"{'✅' if ls[0][2] > 0 else '❌'} {'Or' if marche == 'or' else 'Nasdaq'} · {NOMS_STRAT[code]} terminé : " + ls[0][1].split(" : ", 1)[1])
    for s, lignes in faits:
        if not lignes:
            continue
        if not important(cfg, state, s["code"]):
            if cconf(cfg, "demo").get("messages", True):  # démo seulement : message court, sans sonnerie
                send(f"{'🟢 *BUY' if s['dir'] == 1 else '🔴 *SELL'} {TITRE_MARCHE[marche]}* · {NOMS_STRAT[s['code']]}\n"
                     + (f"Entrée : {pxr(s['entree'])} · ✋ SL : {pxr(s['sl'])}\n" if s.get("entree") else "") + "\n".join(x for _, x in lignes),
                     buttons=pris_keyboard(s["tid"]), silencieux=True)
            continue
        votes = verdict = err = None
        if marche == "nas" and s.get("entree"):
            try:
                with compte_env(src):
                    votes, ctx = contexte_nas(B, now, s["dir"])
                if cfg.get("ai_review", True):
                    verdict, err = note_nas(cfg, state, s, votes, ctx)
            except Exception as e:  # noqa: BLE001
                err = str(e)
                print(f"Note impossible ({e})")
        if verdict:
            for c in COMPTES:
                p = moteur_state(state)["pos"][c].get(s["code"])
                if p and p["sid"] == s["sid"]:
                    p["note"] = verdict["note"]
        send(message_signal(s, marche, lignes, votes, verdict, err), buttons=pris_keyboard(s["tid"]))
    if petits and cconf(cfg, "demo").get("messages", True):
        send("⚡ *Démo*\n" + "\n".join(petits), silencieux=True)


def stats_txt(code):
    a = STATS_STRAT.get(code)
    return f"{a[0]} trades, {a[1]} % gagnants, {rtxt(a[2])} en moyenne" if a else "pas de statistique"


def message_signal(s, marche, lignes, votes, verdict, err):
    out = [f"{'🟢 *BUY' if s['dir'] == 1 else '🔴 *SELL'} {TITRE_MARCHE[marche]}*", f"_{NOMS_STRAT[s['code']]}_", ""]
    if s.get("entree"):
        out += [f"Entrée : {pxr(s['entree'])}", f"✋ SL : {pxr(s['sl'])} (-1R)"]
    if s["code"] in SORTIES:
        out.append(f"⏰ Sortie {SORTIES[s['code']]}")
    out.append(f"📊 Test 5 ans : {stats_txt(s['code'])}")
    if votes:
        out.append(f"🗳️ Accord *{sum(votes)}/5* (info) · " + " · ".join(("✅" if v else "❌") + lab for v, lab in zip(votes, VOTE_LABELS)))
    if verdict:
        out += [f"🧠 Claude : *{verdict['note']}/10* · {verdict.get('resume', '')}"] + ([f"⚠️ {verdict['vigilance']}"] if verdict.get("vigilance") else [])
    elif err:
        out.append(f"🧠 Note de Claude indisponible ({str(err)[:80]})")
    return "\n".join(out + ["", "💼 *Comptes*"] + [x for _, x in lignes])


def contexte_nas(B, now, sg):
    """Vote des 5 stratégies de fond sur le Nasdaq et contexte pour Claude."""
    h1, cadre = cadre_nas(B)
    x = pd.DataFrame(index=h1.index)
    add_cadre(h1, x, cadre)
    row, jour = x.iloc[-1], B.srv.normalize()
    old = B["D1"][B["D1"].index < jour]
    c = old["Close"]
    fmt = lambda z, f: "\n".join(f"{i.strftime(f)} O{r.Open:.0f} H{r.High:.0f} L{r.Low:.0f} C{r.Close:.0f}" for i, r in z.iterrows())
    news, _ = news_around(now)
    txt = "\n".join([
        f"Heure de Paris : {hhmm(now)} ({['lundi', 'mardi', 'mercredi', 'jeudi', 'vendredi', 'samedi', 'dimanche'][jour.day_of_week]})",
        f"Clôture d'hier {c.iloc[-1]:.0f} · MM20 {c.tail(20).mean():.0f} · MM50 {c.tail(50).mean():.0f} · MM200 {c.tail(200).mean():.0f}",
        f"Plus haut / bas d'hier : {old['High'].iloc[-1]:.0f} / {old['Low'].iloc[-1]:.0f} · 20 jours : {old['High'].tail(20).max():.0f} / {old['Low'].tail(20).min():.0f}",
        f"ATR journalier (20) : {float(rma(true_range(old), 20).iloc[-1]):.0f} points · variation 5 jours {100 * (c.iloc[-1] / c.iloc[-6] - 1):+.1f} % · 20 jours {100 * (c.iloc[-1] / c.iloc[-21] - 1):+.1f} %",
        f"Part du range journalier moyen déjà faite : {100 * float(row['usedR']):.0f} % · ADX H1 {float(row['adxH1']):.0f}",
        "Annonces USD proches :\n" + ("\n".join(news) if news else "aucune à impact moyen ou fort dans les 8 h"),
        "10 dernières journées :\n" + fmt(old.tail(10), "%d/%m"), "24 dernières bougies H1 (heure de Paris) :\n" + fmt(h1.tail(24).tz_convert(PARIS), "%d/%m %Hh")])
    return votes_of(row, sg), txt


NAS_PROMPT = """Tu es un trader professionnel spécialisé dans le Nasdaq 100 (US100) et un gestionnaire de risque exigeant. On te présente un trade issu d'une stratégie mécanique testée sur 5 ans. Tu l'analyses et tu lui donnes une note sur 10. Ta note est une information pour le trader : elle n'autorise ni ne bloque l'ordre. Elle sera comparée au résultat réel, donc sois juste, pas optimiste.

À savoir sur le Nasdaq :
- Il a tendance à rebondir après une clôture journalière très basse (étude IBS de Pagonidis, confirmée après 2013) : l'achat sur repli profite de cet effet et va souvent contre la tendance courte. Ne le pénalise pas pour cette seule raison ; demande-toi plutôt si le repli est ordinaire ou si c'est le début d'un krach.
- Les cassures et le suivi de tendance gagnent peu souvent (un trade sur trois ou quatre) : les gains viennent de quelques grandes journées. Une cassure après un range déjà très étendu, ou juste sous un niveau majeur, est plus fragile.
- Les annonces américaines (inflation, emploi, Fed) à 14h30 et 20h de Paris, et l'ouverture de New York à 15h30, provoquent des retournements violents.
- Les votes de tendance ne prédisent pas bien ces stratégies : utilise la ligne « CAS SEMBLABLES », pas ton intuition.

MÉTHODE OBLIGATOIRE, dans le champ « analyse », dans l'ordre, avant de noter :
1. Base : lis « CAS SEMBLABLES ». Pars de 6 si le résultat moyen est positif, de 5 sinon.
2. Tendance : D1, momentum, H4, H1, et ce que cela change pour CETTE stratégie.
3. Place : à combien de R est le premier obstacle réel (hier, 20 jours, chiffre rond de 500 points) ?
4. SL : logique et assez loin par rapport à l'ATR ?
5. Moment : heure, annonces, part du range déjà faite.
6. L'avocat du diable : la meilleure raison de ne PAS prendre ce trade. Si elle est solide, baisse la note.
Une note de 9 ou 10 est rare. Utilise seulement les données fournies ; si une donnée manque, dis-le.

Réponds uniquement avec cet objet JSON, sans autre texte :
{"analyse": "les 6 étapes, une phrase courte chacune (120 mots max au total)", "note": entier de 1 à 10, "resume": "une phrase courte (20 mots max)", "vigilance": "le principal point à surveiller, en quelques mots"}"""


def note_nas(cfg, state, s, votes, ctx):
    """Analyse et note de Claude (/10), pour information. Retourne (verdict, erreur)."""
    by, code = {}, s["code"]
    for t in moteur_state(state)["trades"]:
        if t.get("note"):
            by.setdefault(t["note"], []).append(t["r"])
    txt = (f"Trade : {'ACHAT' if s['dir'] == 1 else 'VENTE'} US100\nStratégie : {NOMS_STRAT[code]} — {REGLE_STRAT.get(code, 'stratégie mécanique')}\n"
           f"Entrée {s['entree']:.0f} · SL {s['sl']:.0f} (1R = {abs(s['entree'] - s['sl']):.0f} points) · sortie {SORTIES.get(code, 'selon la stratégie')}\n"
           f"Votes de fond : {sum(votes)}/5 ({', '.join(f'{lab} : ' + ('oui' if v else 'non') for lab, v in zip(VOTE_LABELS, votes))})\n\n"
           f"CAS SEMBLABLES (5 ans) : {stats_txt(code)}\n"
           + ("TES NOTES PASSÉES : " + " · ".join(f"{k}/10 : {len(v)} trades, {np.mean(v):+.2f}R" for k, v in sorted(by.items())) + "\n" if sum(map(len, by.values())) >= 10 else "")
           + f"\nContexte :\n{ctx}")
    verdict, err = call_claude(cfg, NAS_PROMPT, [{"type": "text", "text": txt}], 1500, need="note")
    if verdict is None:
        return None, err
    note = int(round(float(verdict["note"])))
    if not 1 <= note <= 10:
        return None, f"note invalide ({verdict['note']})"
    verdict["note"] = note
    print(f"{NOMS_STRAT[code]}, note de Claude : {note}/10 · {verdict.get('analyse', 'analyse absente')}")
    return verdict, None


def adopter(cfg, state):
    """Positions du bot ouvertes chez le broker mais inconnues de son état (arrêt au mauvais moment) : il en reprend le suivi."""
    m = moteur_state(state)
    attente = {(c, s["code"]) for c, _, s in m["attente"]}
    for c in COMPTES:
        if not compte_on(cfg, c):
            continue
        connues = {x["id"] for p in m["pos"][c].values() for x in p["ids"]}
        with compte_env(c):
            perdues = {}
            for p in _positions():
                r = re.match(rf"{COMPTES[c]['tag']}M-([A-Z0-9]{{2}}) (\d{{10}}) ([AV])\d?$", p["comment"])
                if r and p["id"] not in connues and r.group(1) in MARCHE and (c, r.group(1)) not in attente and not m["pos"][c].get(r.group(1)):
                    perdues.setdefault(r.groups(), []).append(p)
            if not perdues:
                continue
            info = lire_compte(c)
            for (code, quand, cote), ps in perdues.items():
                q, sg = pd.to_datetime(quand, format="%y%m%d%H%M"), 1 if cote == "A" else -1
                e, sl = float(ps[0]["openPrice"]), float(ps[0]["stopLoss"] or 0)
                if not sl:
                    continue
                vp = valeur_point(bs_call("GET", f"/symbols/{urllib.parse.quote(ps[0]['symbol'])}") or {}, info)
                m["pos"][c][code] = dict(ids=[dict(id=p["id"], tp=p["takeProfit"] or None) for p in ps], dir=sg, entree=e, sl=sl, risque=abs(e - sl), pas=abs(e - sl), base=e,
                                         lot=round(sum(p["volume"] for p in ps), 4), vp=vp, cent=est_cent(info), sym=ps[0]["symbol"], jour=str(q.date()), sid=f"{code}|{quand}|{q}",
                                         t=(q - pd.Timedelta(hours=7)).tz_localize(NY, ambiguous=True, nonexistent="shift_forward").tz_convert("UTC").isoformat())
                send(f"🔎 {COMPTES[c]['titre']} : je reprends le suivi d'un trade {NOMS_STRAT[code]} déjà ouvert.")


def run_moteur(cfg, state):
    """Toutes les stratégies mécaniques, sur tous les comptes actifs. Passe en premier : chaque minute compte pour l'entrée."""
    now = pd.Timestamp.now(tz="UTC")
    if not spot_open_mask(pd.DatetimeIndex([now]))[0]:
        return
    m, pannes = moteur_state(state), []
    comptes = [c for c in COMPTES if compte_actif(cfg, state, c)]
    try:
        adopter(cfg, state)
    except DemoError as e:
        pannes.append(f"positions : {e}")
    if m["attente"]:
        pannes += reessayer(cfg, state, now)
    for marche in ("nas", "or"):
        codes = [k for k in MARCHE if MARCHE[k] == marche and (any(float(cconf(cfg, c)["risques"].get(k) or 0) > 0 for c in comptes)
                                                               or any(m["pos"][c].get(k) for c in COMPTES))]
        if not codes:
            continue
        try:
            pannes += moteur_marche(cfg, state, marche, codes, comptes, now)
        except DemoError as e:
            pannes.append(str(e))
    print(f"Moteur : {sum(len(m['pos'][c]) for c in COMPTES)} position(s) suivie(s), {len(m['virt'])} stratégie(s) en trade")
    if pannes:
        raise DemoError(" ; ".join(dict.fromkeys(pannes)))


# ───────────────────────────── résultats réels de la semaine et du mois ─────────────────────────────
# Lus dans l'historique du broker (profit, commission, swap et frais). Seuls les trades terminés comptent.
RES_NOMS = {"or": "Or 5/5", "balke": "Range Balke", "VO": "Volatilité Nasdaq", "OU": "Ouverture Nasdaq", **NOMS_STRAT, "main": "À la main"}
RES_CACHE = {}
MOIS_FR = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")


def res_type(comment):
    """Stratégie d'une position d'après le commentaire de son ordre d'ouverture."""
    c = str(comment or "").upper()
    if "BALKE" in c:
        return "balke"
    r = re.match(r"(?:XB|FT|LV)M-([A-Z0-9]{2}) ", c) or re.match(r"(?:FT)?NQ(RP|VO|OU)\b", c)  # NQ : ordres d'avant la v4
    if r:
        return r.group(1) if r.group(1) in RES_NOMS else "main"
    return "or" if re.match(r"(?:XB|FT|LV)[0-9A-F]{8}\b", c) else "main"


def res_debuts(now):
    """Début de la semaine (lundi 0h) et du mois, heure de Paris."""
    p = now.tz_convert(PARIS).normalize()
    return (p.tz_localize(None) - pd.Timedelta(days=p.day_of_week)).tz_localize(PARIS), p.tz_localize(None).replace(day=1).tz_localize(PARIS)


def res_sl(cfg, compte):
    """{identifiant de position: (SL de départ, valeur d'un point pour 1 lot)} pour les trades du bot, d'après son état."""
    state, out = DEMO.get("state") or {}, {}
    oz = float(cfg.get("oz_per_lot", 100))
    for t in ((state.get(compte) or {}).get("trades") or {}).values():
        sl, p = t.get("sl"), t.get("positions") or []
        if sl is None and len(p) > 1:  # anciens trades : SL retrouvé avec l'écart entre TP1 et TP2
            r1, r2 = float(cfg["tp1_r"]), float(cfg["tp2_r"])
            if r2 > r1:
                sl = p[0]["tp"] - (p[1]["tp"] - p[0]["tp"]) / (r2 - r1) * (r1 + 1)
        if sl is not None:
            out.update({str(x["id"]): (float(sl), float(t.get("vp") or oz)) for x in p})
    b, n = state.get("balke_ftmo" if compte == "ftmo" else "balke") or {}, state.get("nasdaq") or {}  # trades d'avant la v4
    for t in (b.get("trades") or []) + [x for x in n.get("trades") or [] if x.get("compte") == compte]:
        if t and t.get("sl") and t.get("id"):
            out[str(t["id"])] = (float(t["sl"]), float(t.get("contrat") or 1))
    m = moteur_state(state)
    for t in [x for x in m["trades"] if x["compte"] == compte]:
        out.update({str(i): (float(t["entree"]) - t["dir"] * float(t["risque"]), float(t["contrat"])) for i in t["ids"]})
    for t in m["pos"].get(compte, {}).values():
        out.update({str(x["id"]): (float(t["entree"]) - t["dir"] * float(t["risque"]), float(t["vp"])) for x in t["ids"]})
    return out


def res_deals(cfg, compte):
    """Sorties de positions des dernières semaines : date, stratégie, identifiant du trade, résultat net. Le compte doit être sélectionné."""
    old = RES_CACHE.get(compte)
    if old and time.time() - old[0] < 60:
        return old[1]
    now = pd.Timestamp.now(tz="UTC")
    first = min(res_debuts(now))
    end = int(now.timestamp()) + 2 * 86400  # l'heure du broker est en avance sur UTC
    rows = None
    for back in (21, 7, 1):  # on remonte avant le début du mois pour retrouver l'ouverture des trades ; moins loin si c'est trop long
        try:
            rows = bs_call("GET", f"/history/deals?from={int(first.timestamp()) - back * 86400}&to={end}") or []
            break
        except DemoError as e:
            if "range_too_large" not in str(e):
                raise
    if rows is None:
        raise DemoError("historique trop long pour le broker")
    opened, out = {}, []
    for d in rows:
        if d.get("type") in ("buy", "sell") and d.get("entry") == "in":
            o = opened.setdefault(d.get("position"), dict(c=d.get("comment"), cost=0.0, vol=0.0, prix=float(d.get("price") or 0)))
            o["cost"] += sum(float(d.get(k) or 0) for k in ("profit", "commission", "swap", "fee"))
            o["vol"] += float(d.get("volume") or 0)
    # risque de départ de chaque trade du bot ; un signal or = toutes ses positions ensemble (4 positions au SL = -1R)
    sls, risk = res_sl(cfg, compte), {}
    for pid, o in opened.items():
        o["kind"] = res_type(o["c"])
        o["tid"] = str(o["c"]).split(" ")[0] if o["kind"] == "or" else str(pid)
        sl = sls.get(str(pid))
        one = abs(o["prix"] - sl[0]) * o["vol"] * sl[1] if sl and o["kind"] != "main" else 0
        old_r = risk.get(o["tid"], 0.0)
        risk[o["tid"]] = old_r + one if one and old_r is not None else None
    for d in rows:
        if d.get("type") not in ("buy", "sell") or d.get("entry") not in ("out", "out_by", "inout"):
            continue
        o = opened.get(d.get("position"))
        part = min(float(d.get("volume") or 0) / o["vol"], 1.0) if o and o["vol"] else 0.0
        net = sum(float(d.get(k) or 0) for k in ("profit", "commission", "swap", "fee")) + (o["cost"] * part if o else 0.0)
        # heure du broker = New York + 7 h
        t = (pd.Timestamp(int(d["time_msc"]), unit="ms") - pd.Timedelta(hours=7)).tz_localize(NY, ambiguous=True, nonexistent="shift_forward").tz_convert(PARIS)
        kind, tid = (o["kind"], o["tid"]) if o else ("main", str(d.get("position")))
        out.append(dict(t=t, kind=kind, tid=tid, net=net, r=net / risk[tid] if risk.get(tid) else None))
    RES_CACHE[compte] = (time.time(), out)
    return out


def res_somme(deals, debut, kinds=None):
    """(net, nombre de trades, gagnants, net par stratégie, R par trade, R par stratégie). Les 3 ou 4 positions d'un signal or comptent pour un seul trade."""
    x = [d for d in deals if d["t"] >= debut and (kinds is None or d["kind"] in kinds)]
    par, tr, rt, rk = {}, {}, {}, {}
    for d in x:
        par[d["kind"]] = par.get(d["kind"], 0.0) + d["net"]
        tr[d["tid"]] = tr.get(d["tid"], 0.0) + d["net"]
        if d["r"] is not None:
            rt[d["tid"]] = rt.get(d["tid"], 0.0) + d["r"]
            rk[d["kind"]] = rk.get(d["kind"], 0.0) + d["r"]
    return sum(par.values()), len(tr), sum(v > 0 for v in tr.values()), par, rt, rk


def res_lignes(cfg, compte, info=None, kinds=None):
    """Bloc « semaine / mois » d'un compte. Ne fait jamais échouer la réponse qui le contient."""
    solde = info["solde"] if info else None
    try:
        with compte_env(compte):
            deals = res_deals(cfg, compte)
    except Exception as e:  # noqa: BLE001
        print(f"Résultats {compte} illisibles ({e})")
        return ["📅 Résultats de la semaine et du mois indisponibles pour l'instant"]
    now = pd.Timestamp.now(tz="UTC")
    sem, mois = res_debuts(now)
    out = []
    for nom, debut in (("Semaine", sem), (f"Mois ({MOIS_FR[mois.month - 1]})", mois)):
        net, n, win, par, rt, rk = res_somme(deals, debut, kinds)
        if not n:
            out.append(f"📅 {nom} : aucun trade terminé")
            continue
        total = net if kinds is None else res_somme(deals, debut)[0]
        base = solde - total if solde else 0
        out.append(f"📅 {nom} : *{argent(net, info, True)}*" + (f" ({100 * net / base:+.2f} %)" if base > 0 else "")
                   + f" · {n} trade{'s' if n > 1 else ''}, {win} gagnant{'s' if win > 1 else ''}")
        if rt:
            out.append(f"   ⚖️ {'Ratio' if len(rt) == n else 'Ratio des trades du bot'} : gagnés {rtxt(sum(v for v in rt.values() if v > 0))} · "
                       f"perdus {rtxt(sum(v for v in rt.values() if v < 0))} · net *{rtxt(sum(rt.values()))}*")
        if len(par) > 1:
            out.append("   " + " · ".join(f"{RES_NOMS[k]} {argent(par[k], info, True)}" + (f" ({rtxt(rk[k])})" if k in rk else "")
                                       for k in sorted(par, key=lambda k: -par[k])))
    return out


def res_bilan(cfg):
    """Résultats réels de tous les comptes, pour /bilan et le bilan automatique du vendredi."""
    out = []
    for c, inf in COMPTES.items():
        if compte_on(cfg, c):
            try:
                with compte_env(c):
                    info = lire_compte(c)
            except Exception:  # noqa: BLE001
                info = None
            out += [inf["titre"] + (f" · solde {argent(info['solde'], info)}" if info else "")] + res_lignes(cfg, c, info)
    return "\n━━━━━━━━━━\n💼 *Résultats réels* (trades terminés, frais compris)\n" + "\n".join(out) if out else ""


def strategies_status(cfg, state):
    """Réponse à /strategies : ce que chaque compte joue, les trades en cours et les résultats depuis la v4."""
    m, out = moteur_state(state), ["🧩 *Stratégies du bot*"]
    for c, inf in COMPTES.items():
        if not compte_on(cfg, c):
            continue
        d = cconf(cfg, c)
        u = "$" if d["unite"] == "usd" else "%"
        out += ["", f"{inf['titre']} · risque par signal"]
        for marche, nom in (("or", "Or"), ("nas", "Nasdaq")):
            l = [f"{NOMS_STRAT[k]} {float(v):g} {u}" for k, v in d["risques"].items() if MARCHE.get(k, "or") == marche and float(v) > 0]
            if l:
                out.append(f"• {nom} : " + " · ".join(l))
        for k, p in m["pos"][c].items():
            out.append(f"   ▶️ {NOMS_STRAT[k]} : {'BUY' if p['dir'] == 1 else 'SELL'} {lot_txt(p['lot'])} lot à {pxr(p['entree'])}, SL {pxr(p['sl'])}")
        par = {}
        for t in m["trades"]:
            if t["compte"] == c:
                par.setdefault(t["code"], []).append(t["r"])
        if par:
            out.append("   Terminés : " + " · ".join(f"{NOMS_STRAT[k]} {len(v)} ({sum(x > 0 for x in v)} ✅, {rtxt(sum(v))})" for k, v in sorted(par.items(), key=lambda z: -sum(z[1]))))
    by = {}
    for t in m["trades"]:
        if t.get("note"):
            by.setdefault(t["note"], []).append(t["r"])
    if by:
        out += ["", "🧠 Par note de Claude : " + " · ".join(f"{k}/10 : {len(v)} trades, {np.mean(v):+.2f}R" for k, v in sorted(by.items()))]
    return "\n".join(out)


def moteur_test(cfg, state):
    """Pour /test : comptes, symboles, bougies et calcul de toutes les stratégies. Aucun ordre."""
    lignes, now = [], pd.Timestamp.now(tz="UTC")
    for c, inf in COMPTES.items():
        if not compte_on(cfg, c):
            continue
        with compte_env(c):
            info = lire_compte(c)
            t = []
            for marche in ("or", "nas"):
                sym, spec = fiche(state, c, marche)
                t.append(f"{sym.replace('_', ' ')} (1 lot = {argent(valeur_point(spec, info), info)} par {'$' if marche == 'or' else 'point'})")
            lignes.append(f"{inf['icone']} {argent(info['solde'], info)} · " + " · ".join(t))
    src = next((c for c in ("demo", "ftmo", "live") if compte_on(cfg, c)), None)
    if src is None:
        return "aucun compte relié"
    ok, ko = 0, []
    with compte_env(src):
        for marche in ("or", "nas"):
            sym, _ = fiche(state, src, marche)
            B = None
            for code in [k for k in MARCHE if MARCHE[k] == marche and any(float(cconf(cfg, c)["risques"].get(k) or 0) > 0 for c in COMPTES)]:
                try:
                    if B is None:
                        srv = server_now(now)
                        B = Bougies(sym, marche, srv)
                    tab = table_nc(cfg, B) if code == "NC" else strategies.table(code, B)
                    ok += len(tab) > 0
                except Exception as e:  # noqa: BLE001
                    ko.append(f"{NOMS_STRAT[code]} ({str(e)[:60]})")
    if ko:
        raise DemoError("stratégies en erreur : " + ", ".join(ko))
    return f"{ok} stratégies calculées\n   " + "\n   ".join(lignes)


# ───────────────────────────── Nasdaq (US100) : 3 stratégies, démo et FTMO ─────────────────────────────
# Bougies et prix lus chez le broker (Brokersocket). Heure serveur = New York + 7 h. Réglages : bloc "nasdaq" de config.json.
# - repli : achat à 8h (Paris) si la veille a clôturé dans les 20 % les plus bas de sa bougie ; sortie à 8h après une clôture
#   dans la moitié haute ; SL 1,5 ATR journalier.
# - volatilite (L. Williams) : le prix s'écarte de l'ouverture du jour de la moitié du range de la veille ; SL à l'ouverture du jour.
# - ouverture : cassure du range 9h30-10h00 de New York ; SL de l'autre côté du range ; sortie 15h40.
# Tous les signaux sont exécutés, comme au test : exiger 5/5 ne laissait presque plus de trades. Le vote /5 et la note de Claude /10
# sont calculés, affichés et enregistrés pour chaque trade, sans le bloquer.
NAS_DEFAULTS = {"actif": False, "ftmo": False, "note_claude": True, "palier_usd": 2000, "palier_ftmo_usd": 10000,
                "lot_par_palier": {"repli": 0.10, "volatilite": 0.05, "ouverture": 0.05}, "max_lots": 10.0, "essais_max": 3}
NAS_NOM = {"repli": "Achat sur repli", "volatilite": "Cassure de volatilité (Williams)", "ouverture": "Cassure des 30 min d'ouverture"}
NAS_CODE = {"repli": "RP", "volatilite": "VO", "ouverture": "OU"}
NAS_SORTIE = {"repli": "à 8h, après une clôture journalière dans la moitié haute de la bougie", "volatilite": "vers 22h",
              "ouverture": "vers 21h40"}
NAS_REGLE = {
    "repli": "achat d'un repli : la veille a clôturé dans les 20 % les plus bas de sa bougie. Trade de retour, souvent contre la tendance courte : "
             "c'est normal que plusieurs votes de tendance soient contre lui.",
    "volatilite": "cassure : le prix s'est écarté de l'ouverture du jour d'au moins la moitié du range de la veille. SL à l'ouverture du jour, sortie le soir.",
    "ouverture": "cassure du plus haut ou du plus bas des 30 premières minutes de New York. SL de l'autre côté de ce range, sortie avant la clôture."}
# Test sur US100, 21/12/2021 - 27/11/2026, spread et swap compris : (trades, % gagnants, résultat moyen en R) ; puis par vote /5.
NAS_STATS = {
    'repli': dict(tout=(198, 65, 0.12), votes={0: (48, 56, 0.06), 1: (36, 69, 0.14), 2: (54, 65, 0.12), 3: (36, 72, 0.16), 4: (20, 70, 0.12), 5: (4, 50, 0.09)}),
    'volatilite': dict(tout=(856, 50, 0.07), votes={0: (98, 48, 0.05), 1: (179, 50, 0.1), 2: (149, 58, 0.19), 3: (152, 48, 0.02), 4: (194, 52, 0.07), 5: (84, 43, -0.11)}),
    'ouverture': dict(tout=(1537, 50, 0.04), votes={0: (220, 42, 0.01), 1: (321, 48, 0.04), 2: (250, 52, 0.04), 3: (278, 52, 0.01), 4: (330, 52, 0.12), 5: (136, 50, -0.02)}),
}
NAS_FIN = {"volatilite": 23 * 60, "ouverture": 22 * 60 + 40}  # minutes, heure serveur
NAS_PREFIXES = ("US100.CASH", "NAS100", "US100", "USTEC", "USTECH", "NDX100")


def nas_cfg(cfg):
    d = {**NAS_DEFAULTS, **(cfg.get("nasdaq") or {})}
    d["lot_par_palier"] = {**NAS_DEFAULTS["lot_par_palier"], **(d.get("lot_par_palier") or {})}
    return d


def nas_state(state):
    n = state.setdefault("nasdaq", {})
    for k, v in (("symboles", {}), ("faits", []), ("attente", []), ("comptes", {}), ("trades", [])):
        n.setdefault(k, v)
    for c in ("demo", "ftmo"):
        n["comptes"].setdefault(c, {})
    return n


def nas_comptes(cfg):
    """Comptes sur lesquels le Nasdaq est exécuté."""
    d = nas_cfg(cfg)
    return [c for c, ok in (("demo", d["actif"] and demo_on(cfg)), ("ftmo", d["actif"] and d["ftmo"] and ftmo_on(cfg))) if ok]


def nas_env(compte):
    return ftmo_account_env() if compte == "ftmo" else contextlib.nullcontext()


def nas_symbol(n, compte):
    """Nom exact du Nasdaq au comptant chez ce broker (NAS100.s, US100.cash…), jamais le contrat à terme."""
    if compte in n["symboles"]:
        return n["symboles"][compte]
    names = [str(s) for s in (mapi({}, "GET", "/symbols") or [])]
    for pre in NAS_PREFIXES:
        found = sorted((s for s in names if s.upper().startswith(pre) and "FT" not in s.upper()[len(pre):] and "FUT" not in s.upper()), key=len)
        if found:
            n["symboles"][compte] = found[0]
            return found[0]
    raise DemoError("Nasdaq introuvable chez le broker")


def nas_bars(sym, tf, count):
    """Bougies du broker, index = heure serveur (sans fuseau). La dernière peut être en formation."""
    rows = bs_call("GET", f"/symbols/{urllib.parse.quote(sym)}/bars?timeframe={tf}&count={count}") or []
    if not rows:
        raise DemoError(f"bougies {tf} {sym} indisponibles")
    df = pd.DataFrame({k: [float(r[c]) for r in rows] for k, c in
                       (("Open", "open"), ("High", "high"), ("Low", "low"), ("Close", "close"), ("Volume", "tick_volume"))},
                      index=pd.to_datetime([int(r["time"]) for r in rows], unit="s"))
    return df[~df.index.duplicated(keep="last")].sort_index()


def nas_quote(sym):
    q = mapi({}, "GET", f"/symbols/{urllib.parse.quote(sym)}/current-price") or {}
    bid, ask = float(q.get("bid") or 0), float(q.get("ask") or 0)
    if not (5000 < bid <= ask) or ask - bid > 0.001 * bid:
        raise DemoError(f"cotation {sym} anormale ({bid} / {ask})")
    return bid, ask


def nas_clock(now):
    """(date serveur, minutes serveur, heure de Paris)."""
    day, mn = server_clock(now)
    return day, mn, now.tz_convert(PARIS).hour


def nas_fresh(m5, now):
    """Vrai si le marché cote : dernière bougie 5m ouverte il y a moins de 15 min (l'heure du broker peut être décalée d'1 h l'été)."""
    s = now.tz_convert(NY).tz_localize(None) + pd.Timedelta(hours=7)
    late = (s - m5.index[-1]).total_seconds() / 60
    return any(-2 <= late + k <= 15 for k in (0, 60, -60))


def nas_jour(d1, m5, day):
    """Bougies journalières, avec la dernière journée terminée arrêtée à 16h15 de New York comme dans le test."""
    old = d1.index[d1.index.date < day]
    if len(old):
        k = m5.index.hour * 60 + m5.index.minute
        w = m5[(m5.index.date == old[-1].date()) & (k < 23 * 60 + 15)]
        if len(w) >= 200 and w.index[0].hour <= 1:  # journée entière disponible en 5 minutes
            d1 = d1.copy()
            d1.loc[old[-1], ["High", "Low", "Close"]] = [w["High"].max(), w["Low"].min(), w["Close"].iloc[-1]]
    return d1


def nas_ibs(d1, day):
    """Position de la clôture de la dernière journée terminée dans sa bougie : 0 = tout en bas, 1 = tout en haut."""
    b = d1[d1.index.date < day].iloc[-1]
    return (b["Close"] - b["Low"]) / (b["High"] - b["Low"]) if b["High"] > b["Low"] else 0.5


def nas_signals(d1, m5, bid, now):
    """Signaux valables maintenant : dictionnaires strat, dir, risque (distance du SL en points), info."""
    day, mn, hp = nas_clock(now)
    old = d1[d1.index.date < day]
    if day.weekday() > 4 or len(old) < 40:
        return []
    prev, out = old.iloc[-1], []
    if 8 <= hp < 10:
        ibs = nas_ibs(d1, day)
        if ibs < 0.2:
            out.append(dict(strat="repli", dir=1, risque=1.5 * float(rma(true_range(old), 20).iloc[-1]),
                            info=f"Clôture de la veille dans les {max(ibs * 100, 1):.0f} % les plus bas de sa bougie"))
    if hp >= 8 and 65 <= mn < 21 * 60:
        today = d1[d1.index.date == day]
        half = 0.5 * float(prev["High"] - prev["Low"])
        if len(today) and half > 0:
            o0 = float(today["Open"].iloc[0])
            sg = 1 if bid >= o0 + half else -1 if bid <= o0 - half else 0
            if sg:
                out.append(dict(strat="volatilite", dir=sg, risque=abs(bid - o0),
                                info=f"Écart de {abs(bid - o0):.0f} points avec l'ouverture du jour (seuil {half:.0f})"))
    if 17 * 60 <= mn < NAS_FIN["ouverture"]:
        # range 9h30-10h00 de New York = 16h30-17h00 serveur
        k = m5.index.hour * 60 + m5.index.minute
        rg = m5[(m5.index.date == day) & (k >= 990) & (k < 1020)]
        if len(rg) >= 6:
            hi, lo = float(rg["High"].max()), float(rg["Low"].min())
            sg = 1 if bid > hi else -1 if bid < lo else 0
            if sg:
                out.append(dict(strat="ouverture", dir=sg, risque=abs(bid - (lo if sg == 1 else hi)),
                                info=f"Range d'ouverture {pxr(lo)} - {pxr(hi)}, cassé par le {'haut' if sg == 1 else 'bas'}"))
    return [s for s in out if s["risque"] > 0.0005 * bid]


def nas_lots(d, compte, strat, balance, spec):
    """Lot flexible : base de la stratégie × paliers complets du solde. FTMO : palier prudent, au moins une base."""
    k = max(1, int(balance / float(d["palier_ftmo_usd"]) + 1e-9)) if compte == "ftmo" else int(balance / float(d["palier_usd"]) + 1e-9)
    contract = float(spec.get("contractSize") or 1)
    step = float(spec.get("volumeStep") or 0.01)
    raw = min(k * float(d["lot_par_palier"][strat]) / contract, float(d["max_lots"]), float(spec.get("maxVolume") or 1e9))
    lots = round(np.floor(raw / step + 1e-9) * step, 4)
    return (float(lots) if lots >= float(spec.get("minVolume") or step) - 1e-9 else 0.0), contract


def nas_refus_ftmo(cfg, state, info, loss):
    """Mêmes limites que l'or sur FTMO, positions or et Nasdaq comptées ensemble. Raison du refus, ou ''."""
    f = ftmo_cfg(cfg)
    day_loss = ftmo_day_loss(ftmo_state(state), info)
    if loss > f["perte_max_signal_usd"] + 1e-9:
        return f"SL trop loin ({loss:.0f} $, maximum {f['perte_max_signal_usd']:.0f} $)"
    if day_loss >= f["stop_jour_usd"]:
        return f"stop du jour atteint (-{day_loss:.0f} $)"
    worst = ftmo_open_risk(_positions(), None, None) + loss
    if day_loss + worst > f["limite_jour_usd"]:
        return f"il pourrait dépasser la limite du jour ({f['limite_jour_usd']:.0f} $)"
    if f["solde_initial"] - float(info.get("equity", 0)) + worst > f["limite_totale_usd"]:
        return f"il pourrait dépasser la perte totale ({f['limite_totale_usd']:.0f} $)"
    return ""


def nas_open(cfg, state, compte, sig, now):
    """Passe le signal sur un compte. Retourne la ligne du message. Lève DemoError si l'issue de l'ordre n'est pas connue."""
    d, n = nas_cfg(cfg), nas_state(state)
    acc, strat, sg = n["comptes"][compte], sig["strat"], sig["dir"]
    titre = "🏆 *FTMO*" if compte == "ftmo" else "⚡ *Démo*"
    if acc.get(strat):
        return f"{titre} : non pris, un trade de cette stratégie est déjà ouvert"
    tag = ("FT" if compte == "ftmo" else "") + f"NQ{NAS_CODE[strat]} {sig['jour'][2:].replace('-', '')} {'A' if sg == 1 else 'V'}"
    with nas_env(compte):
        info = ftmo_account(cfg) if compte == "ftmo" else demo_account(cfg)
        sym = nas_symbol(n, compte)
        spec = mapi({}, "GET", f"/symbols/{urllib.parse.quote(sym)}/specification") or {}
        digits, solde = int(spec.get("digits") or 2), float(info.get("balance", 0))
        found = [p for p in _positions() if tag in str(p.get("comment", ""))]
        if not found:
            bid, ask = nas_quote(sym)
            lots, contract = nas_lots(d, compte, strat, solde, spec)
            if compte == "ftmo" and lots:  # SL très éloigné : lot réduit pour rester sous la perte maximale par signal
                step = float(spec.get("volumeStep") or 0.01)
                room = float(ftmo_cfg(cfg)["perte_max_signal_usd"]) / ((sig["risque"] + (ask - bid)) * contract)
                lots = min(lots, round(float(np.floor(room / step + 1e-9) * step), 4))
                lots = lots if lots >= float(spec.get("minVolume") or step) - 1e-9 else 0.0
            loss = (sig["risque"] + (ask - bid)) * lots * contract
            if not lots:
                return f"{titre} · solde {money0(solde)} : non pris, lot trop petit pour ce solde ou ce SL"
            why = nas_refus_ftmo(cfg, state, info, loss) if compte == "ftmo" else ""
            if why:
                return f"{titre} · solde {money0(solde)}\n   ⛔ non pris : {why}"
            price = ask if sg == 1 else bid
            tries = sig.setdefault("essais", {}).setdefault(compte, 1)
            # même clé tant que l'issue est inconnue : le broker ne peut pas ouvrir deux fois ; nouvelle clé seulement après un refus net
            res = bs_call("POST", "/orders", dict(symbol=sym, type="buy" if sg == 1 else "sell", volume=lots,
                                                  sl=round(bid - sig["risque"] if sg == 1 else ask + sig["risque"], digits), comment=tag),
                          key=f"{tag}-{tries}".replace(" ", "-")) or {}
            found = [p for p in _positions() if tag in str(p.get("comment", ""))]
            if not found:
                r = res.get("result") or {}
                if res.get("state") in ("rejected", "not_sent", "not_executed"):
                    sig["essais"][compte] = tries + 1
                if res.get("state") not in ("completed", "placed", "partial") or not (r.get("position") or r.get("order")):
                    raise DemoError(f"ordre non confirmé ({res.get('state', '?')} {res.get('message', '')})")
                found = [dict(id=str(r.get("position") or r.get("order")), openPrice=r.get("price") or price, volume=lots, stopLoss=None)]
        p, contract = found[0], float(spec.get("contractSize") or 1)
        entry, vol = float(p.get("openPrice") or 0), float(p.get("volume") or 0)
        sl = float(p.get("stopLoss") or 0) or round(entry - sg * sig["risque"], digits)
    acc[strat] = dict(id=str(p["id"]), sid=sig["sid"], dir=sg, entree=entry, sl=sl, risque=abs(entry - sl), lot=vol, contrat=contract,
                      jour=sig["jour"], t=now.isoformat(), votes=sig.get("votes"), note=sig.get("note"), sym=sym)
    sig["entree"], sig["sl"] = sig.get("entree") or entry, sig.get("sl") or sl
    return (f"{titre} · solde {money0(solde)}\n   ✅ {vol:g} lot à {pxr(entry)} · SL {pxr(sl)} · perte au SL : "
            f"{money0(abs(entry - sl) * vol * contract)}")


def nas_manage(cfg, state, compte, now):
    """Suit les positions Nasdaq d'un compte : SL touché chez le broker, ou fermeture à l'heure de sortie."""
    n = nas_state(state)
    acc = n["comptes"][compte]
    if not any(acc.values()):
        return
    day, mn, hp = nas_clock(now)
    with nas_env(compte):
        sym = nas_symbol(n, compte)
        m5 = nas_bars(sym, "M5", 1000)
        if not nas_fresh(m5, now):
            return
        bid, ask = nas_quote(sym)
        live = {p["id"]: p for p in _positions()}
        for strat, pos in [(s, p) for s, p in acc.items() if p]:
            here = bid if pos["dir"] == 1 else ask
            if pos["id"] not in live:
                since = pd.Timestamp(pos["t"]).tz_convert(NY).tz_localize(None) + pd.Timedelta(hours=7)
                w = m5[m5.index >= since.floor("5min")]
                hit = len(w) and (w["Low"].min() <= pos["sl"] + 3 if pos["dir"] == 1 else w["High"].max() >= pos["sl"] - 3)
                nas_end(state, compte, strat, pos["sl"] if hit else here, "SL touché" if hit else "position fermée hors du bot")
                continue
            if strat == "repli":
                out = str(day) > pos["jour"] and hp >= 8 and nas_ibs(nas_jour(nas_bars(sym, "D1", 30), m5, day), day) > 0.5
            else:
                out = str(day) != pos["jour"] or mn >= NAS_FIN[strat]
            if not out:
                continue
            res = bs_call("POST", f"/positions/{pos['id']}/close", dict(volume=live[pos["id"]]["volume"]),
                          key=f"nq-close-{pos['id']}-{now.strftime('%Y%m%d%H%M')}") or {}
            if res.get("state") not in ("completed", "placed", "partial") or any(p["id"] == pos["id"] for p in _positions()):
                raise DemoError(f"position {pos['id']} pas encore fermée ({res.get('state', '?')} {res.get('message', '')})")
            nas_end(state, compte, strat, float((res.get("result") or {}).get("price") or 0) or here, "sortie prévue")


def nas_end(state, compte, strat, price, why):
    n = nas_state(state)
    pos = n["comptes"][compte][strat]
    n["comptes"][compte][strat] = None
    gain = (price - pos["entree"]) * pos["dir"]
    n["trades"] = (n["trades"] + [dict(pos, compte=compte, strat=strat, sortie=round(price, 2), gain=round(gain, 2), raison=why,
                                       fin=pd.Timestamp.now(tz="UTC").isoformat())])[-600:]
    send(f"{'✅' if gain > 0 else '❌'} *Nasdaq · {NAS_NOM[strat]}* · {'FTMO' if compte == 'ftmo' else 'démo'} terminé ({why})\n"
         f"{'BUY' if pos['dir'] == 1 else 'SELL'} {pxr(pos['entree'])} → {pxr(price)}\n"
         f"Résultat estimé : {usd(gain * pos['lot'] * pos['contrat'])} pour {pos['lot']:g} lot ({rtxt(gain / pos['risque'])}), hors frais")


def nas_utc(df):
    """Index heure serveur → UTC (serveur = New York + 7 h)."""
    z = df.copy()
    z.index = (z.index - pd.Timedelta(hours=7)).tz_localize(NY, ambiguous="NaT", nonexistent="NaT").tz_convert("UTC")
    return z[z.index.notna()]


def nas_contexte(sym, d1, now, sg):
    """Vote des 5 stratégies de fond sur le Nasdaq et contexte pour Claude."""
    h1, h4 = nas_utc(nas_bars(sym, "H1", 1000)), nas_utc(nas_bars(sym, "H4", 500))
    h1, h4 = h1[h1.index + pd.Timedelta(hours=1) <= now], h4[h4.index + pd.Timedelta(hours=4) <= now]
    cadre = build_cadre(h1, d1=d1, h4=h4)
    x = pd.DataFrame(index=h1.index)
    add_cadre(h1, x, cadre)
    row = x.iloc[-1]
    day = nas_clock(now)[0]
    old = d1[d1.index.date < day]
    c = old["Close"]
    fmt = lambda z, f: "\n".join(f"{i.strftime(f)} O{r.Open:.0f} H{r.High:.0f} L{r.Low:.0f} C{r.Close:.0f}" for i, r in z.iterrows())
    news, _ = news_around(now)
    txt = "\n".join([
        f"Heure de Paris : {hhmm(now)} ({['lundi', 'mardi', 'mercredi', 'jeudi', 'vendredi', 'samedi', 'dimanche'][day.weekday()]})",
        f"Clôture d'hier {c.iloc[-1]:.0f} · MM20 {c.tail(20).mean():.0f} · MM50 {c.tail(50).mean():.0f} · MM200 {c.tail(200).mean():.0f}",
        f"Plus haut / bas d'hier : {old['High'].iloc[-1]:.0f} / {old['Low'].iloc[-1]:.0f} · 20 jours : {old['High'].tail(20).max():.0f} / {old['Low'].tail(20).min():.0f}",
        f"ATR journalier (20) : {float(rma(true_range(old), 20).iloc[-1]):.0f} points · variation 5 jours {100 * (c.iloc[-1] / c.iloc[-6] - 1):+.1f} % · 20 jours {100 * (c.iloc[-1] / c.iloc[-21] - 1):+.1f} %",
        f"Part du range journalier moyen déjà faite : {100 * float(row['usedR']):.0f} % · ADX H1 {float(row['adxH1']):.0f}",
        "Annonces USD proches :\n" + ("\n".join(news) if news else "aucune à impact moyen ou fort dans les 8 h"),
        "10 dernières journées :\n" + fmt(old.tail(10), "%d/%m"), "24 dernières bougies H1 (heure de Paris) :\n" + fmt(h1.tail(24).tz_convert(PARIS), "%d/%m %Hh")])
    return votes_of(row, sg), txt


NAS_PROMPT = """Tu es un trader professionnel spécialisé dans le Nasdaq 100 (US100) et un gestionnaire de risque exigeant. On te présente un trade issu d'une stratégie mécanique testée sur 5 ans. Tu l'analyses et tu lui donnes une note sur 10. Ta note est une information pour le trader : elle n'autorise ni ne bloque l'ordre. Elle sera comparée au résultat réel, donc sois juste, pas optimiste.

À savoir sur le Nasdaq :
- Il a tendance à rebondir après une clôture journalière très basse (étude IBS de Pagonidis, confirmée après 2013) : l'achat sur repli profite de cet effet et va souvent contre la tendance courte. Ne le pénalise pas pour cette seule raison ; demande-toi plutôt si le repli est ordinaire ou si c'est le début d'un krach.
- Les cassures ont un avantage faible : moins d'un trade sur deux gagne, les gains viennent de quelques grandes journées. Une cassure après un range déjà très étendu, ou juste sous un niveau majeur, est plus fragile.
- Les annonces américaines (inflation, emploi, Fed) à 14h30 et 20h de Paris, et l'ouverture de New York à 15h30, provoquent des retournements violents.
- Les votes de tendance ne prédisent pas bien ces trois stratégies : utilise la ligne « CAS SEMBLABLES », pas ton intuition.

MÉTHODE OBLIGATOIRE, dans le champ « analyse », dans l'ordre, avant de noter :
1. Base : lis « CAS SEMBLABLES ». Pars de 6 si le résultat moyen est positif, de 5 s'il est nul, négatif, ou mesuré sur moins de 60 trades.
2. Tendance : D1, momentum, H4, H1, et ce que cela change pour CETTE stratégie.
3. Place : à combien de R est le premier obstacle réel (hier, 20 jours, chiffre rond de 500 points) ?
4. SL : logique et assez loin par rapport à l'ATR ?
5. Moment : heure, annonces, part du range déjà faite.
6. L'avocat du diable : la meilleure raison de ne PAS prendre ce trade. Si elle est solide, baisse la note.
Une note de 9 ou 10 est rare. Utilise seulement les données fournies ; si une donnée manque, dis-le.

Réponds uniquement avec cet objet JSON, sans autre texte :
{"analyse": "les 6 étapes, une phrase courte chacune (120 mots max au total)", "note": entier de 1 à 10, "resume": "une phrase courte (20 mots max)", "vigilance": "le principal point à surveiller, en quelques mots"}"""


def nas_stats_txt(strat, nv):
    a, g = NAS_STATS[strat], NAS_STATS[strat]["votes"].get(nv)
    one = lambda s_: f"{s_[0]} trades, {s_[1]} % gagnants, {s_[2]:+.2f}R en moyenne"
    return one(a["tout"]), (one(g) + (" (trop peu pour conclure)" if g[0] < 60 else "")) if g else "aucun cas au test"


def nas_note(cfg, state, sig, ctx):
    """Analyse et note de Claude (/10). Retourne (verdict, erreur)."""
    nv = sum(sig["votes"])
    tout, meme = nas_stats_txt(sig["strat"], nv)
    past = [t for t in nas_state(state)["trades"] if t.get("note")]
    by = {}
    for t in past:
        by.setdefault(t["note"], []).append(t["gain"] / t["risque"])
    txt = (f"Trade : {'ACHAT' if sig['dir'] == 1 else 'VENTE'} US100\nStratégie : {NAS_NOM[sig['strat']]} — {NAS_REGLE[sig['strat']]}\n"
           f"Signal : {sig['info']}\nEntrée {sig['entree']:.0f} · SL {sig['sl']:.0f} (1R = {abs(sig['entree'] - sig['sl']):.0f} points) · pas de TP, sortie {NAS_SORTIE[sig['strat']]}\n"
           f"Votes de fond : {nv}/5 ({', '.join(f'{lab} : ' + ('oui' if v else 'non') for lab, v in zip(VOTE_LABELS, sig['votes']))})\n\n"
           f"CAS SEMBLABLES (5 ans) :\n- Cette stratégie, tous votes : {tout}\n- Cette stratégie avec {nv}/5 : {meme}\n"
           + ("TES NOTES PASSÉES : " + " · ".join(f"{k}/10 : {len(v)} trades, {np.mean(v):+.2f}R" for k, v in sorted(by.items())) + "\n" if len(past) >= 10 else "")
           + f"\nContexte :\n{ctx}")
    verdict, err = call_claude(cfg, NAS_PROMPT, [{"type": "text", "text": txt}], 1500, need="note")
    if verdict is None:
        return None, err
    note = int(round(float(verdict["note"])))
    if not 1 <= note <= 10:
        return None, f"note invalide ({verdict['note']})"
    verdict["note"] = note
    print(f"Nasdaq, note de Claude : {note}/10 · {verdict.get('analyse', 'analyse absente')}")
    return verdict, None


def nas_message(sig, lignes, verdict, err, test=False):
    nv = sum(sig["votes"]) if sig.get("votes") else None
    out = [f"{'🟢' if sig['dir'] == 1 else '🔴'} *{'TEST · ' if test else ''}{'BUY' if sig['dir'] == 1 else 'SELL'} NASDAQ (US100)*", f"_{NAS_NOM[sig['strat']]}_", ""]
    if sig.get("entree"):
        out += [f"Entrée : {pxr(sig['entree'])}", f"✋ SL : {pxr(sig['sl'])} (-1R) · pas de TP"]
    out += [f"⏰ Sortie {NAS_SORTIE[sig['strat']]}", f"📌 {sig['info']}", ""]
    if nv is not None:
        out += [f"🗳️ Accord *{nv}/5* · " + " · ".join(("✅" if v else "❌") + lab for v, lab in zip(sig["votes"], VOTE_LABELS)),
                f"Au test avec {nv}/5 : {nas_stats_txt(sig['strat'], nv)[1]}"]
    if verdict:
        out += [f"🧠 Claude : *{verdict['note']}/10* · {verdict.get('resume', '')}"] + ([f"⚠️ {verdict['vigilance']}"] if verdict.get("vigilance") else [])
    elif err:
        out.append(f"🧠 Note de Claude indisponible ({str(err)[:80]})")
    return "\n".join(out + ["", "💼 *Comptes*"] + lignes)


def run_nasdaq(cfg, state):
    d, n = nas_cfg(cfg), nas_state(state)
    ouverts = [c for c in ("demo", "ftmo") if any(n["comptes"][c].values()) and (demo_on(cfg) if c == "demo" else ftmo_on(cfg))]
    now = pd.Timestamp.now(tz="UTC")
    if not spot_open_mask(pd.DatetimeIndex([now]))[0]:
        return
    pannes = []
    for c in ouverts:  # les sorties d'abord, même si la stratégie vient d'être arrêtée
        try:
            nas_manage(cfg, state, c, now)
        except DemoError as e:
            pannes.append(f"suivi {c} : {e}")
    comptes = nas_comptes(cfg)
    day, mn, hp = nas_clock(now)
    if comptes and day.weekday() <= 4 and hp >= 8 and 65 <= mn < NAS_FIN["ouverture"]:
        if n.get("jour") != str(day):
            n.update(jour=str(day), faits=[], attente=[])
        src = comptes[0]
        with nas_env(src):
            sym = nas_symbol(n, src)
            m5 = nas_bars(sym, "M5", 1000)
            d1 = nas_jour(nas_bars(sym, "D1", 300), m5, day)
            frais = nas_fresh(m5, now)
            sigs = nas_signals(d1, m5, nas_quote(sym)[0], now) if frais else []
        for s in sigs:
            s["sid"], s["jour"] = f"{day}|{s['strat']}|{'A' if s['dir'] == 1 else 'V'}", str(day)
            libre = [c for c in comptes if not n["comptes"][c].get(s["strat"])]
            if s["sid"] in n["faits"] or not libre:
                continue
            n["faits"].append(s["sid"])
            ctx = ""
            try:
                with nas_env(src):
                    s["votes"], ctx = nas_contexte(sym, d1, now, s["dir"])
            except Exception as e:  # noqa: BLE001
                print(f"Nasdaq : vote impossible ({e})")
            lignes = []
            for c in comptes:  # l'ordre part d'abord : la note ne retarde pas l'entrée
                try:
                    lignes.append(nas_open(cfg, state, c, s, now))
                except DemoError as e:
                    lignes.append(f"{'🏆 *FTMO*' if c == 'ftmo' else '⚡ *Démo*'} : ⚠️ {str(e)[:150]} · je réessaie au prochain passage")
                    n["attente"].append([s["sid"], c, now.isoformat(), {k: v for k, v in s.items() if k != "essais"} | {"essais": s.get("essais", {})}])
            verdict = err = None
            if d["note_claude"] and s.get("votes") is not None and s.get("entree"):
                try:
                    verdict, err = nas_note(cfg, state, s, ctx)
                except Exception as e:  # noqa: BLE001
                    err = str(e)
                if verdict:
                    for c in comptes:
                        p = n["comptes"][c].get(s["strat"])
                        if p and p["sid"] == s["sid"]:
                            p["note"] = verdict["note"]
            send(nas_message(s, lignes, verdict, err))
        # ordres dont l'issue était inconnue ou refusés : nouvel essai pendant 20 minutes
        reste = []
        for sid, c, t0, s in ([] if not frais else n["attente"]):
            if t0 == now.isoformat():
                reste.append([sid, c, t0, s])
                continue
            essai = s.get("essais", {}).get(c, 1)
            if (now - pd.Timestamp(t0)).total_seconds() > 1200 or essai > int(d["essais_max"]) or c not in comptes:
                send(f"⚠️ Nasdaq · {NAS_NOM[s['strat']]} : ordre {'FTMO' if c == 'ftmo' else 'démo'} abandonné. Vérifie ce compte dans MT5.")
                continue
            try:
                send(f"🔁 Nasdaq · {NAS_NOM[s['strat']]}, nouvel essai\n" + nas_open(cfg, state, c, s, now))
            except DemoError as e:
                pannes.append(f"ordre {c} : {e}")
                reste.append([sid, c, t0, s])
        if frais:
            n["attente"] = reste
        print(f"Nasdaq : {len(sigs)} signal(s) valable(s), déjà traités aujourd'hui : {len(n['faits'])}" if frais else "Nasdaq : marché fermé")
    if pannes:
        raise DemoError(" ; ".join(pannes))


# ───────────────────────────── résultats réels de la semaine et du mois ─────────────────────────────
# Lus dans l'historique du broker (profit, commission, swap et frais). Seuls les trades terminés comptent.
RES_NOMS = {"or": "Or (bot)", "balke": "Balke", "RP": "Repli Nasdaq", "VO": "Volatilité Nasdaq", "OU": "Ouverture Nasdaq", "main": "À la main"}
RES_CACHE = {}
MOIS_FR = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")


def res_type(comment):
    """Stratégie d'une position d'après le commentaire de son ordre d'ouverture."""
    c = str(comment or "").upper()
    if "BALKE" in c:
        return "balke"
    m = re.match(r"(?:FT)?NQ(RP|VO|OU)\b", c)
    if m:
        return m.group(1)
    return "or" if re.match(r"(?:XB|FT)[0-9A-F]{8}\b", c) else "main"


def res_debuts(now):
    """Début de la semaine (lundi 0h) et du mois, heure de Paris."""
    p = now.tz_convert(PARIS).normalize()
    return (p.tz_localize(None) - pd.Timedelta(days=p.dayofweek)).tz_localize(PARIS), p.tz_localize(None).replace(day=1).tz_localize(PARIS)


def res_sl(cfg, compte):
    """{identifiant de position: (SL de départ, taille du contrat)} pour les trades du bot, d'après son état."""
    state, out = DEMO.get("state") or {}, {}
    oz = float(cfg.get("oz_per_lot", 100))
    for t in ((state.get(compte) or {}).get("trades") or {}).values():
        sl, p = t.get("sl"), t.get("positions") or []
        if sl is None and len(p) > 1:  # anciens trades : SL retrouvé avec l'écart entre TP1 et TP2
            r1, r2 = float(cfg["tp1_r"]), float(cfg["tp2_r"])
            if r2 > r1:
                sl = p[0]["tp"] - (p[1]["tp"] - p[0]["tp"]) / (r2 - r1) * (r1 + 1)
        if sl is not None:
            out.update({str(x["id"]): (float(sl), oz) for x in p})
    b = state.get("balke_ftmo" if compte == "ftmo" else "balke") or {}
    n = state.get("nasdaq") or {}
    for t in ((b.get("trades") or []) + [b.get("pos")] + [x for x in n.get("trades") or [] if x.get("compte") == compte]
              + list(((n.get("comptes") or {}).get(compte) or {}).values())):
        if t and t.get("sl") and t.get("id"):
            out[str(t["id"])] = (float(t["sl"]), float(t.get("contrat") or 1))
    return out


def res_deals(cfg, compte):
    """Sorties de positions des dernières semaines : date, stratégie, identifiant du trade, résultat net. Le compte doit être sélectionné."""
    old = RES_CACHE.get(compte)
    if old and time.time() - old[0] < 60:
        return old[1]
    now = pd.Timestamp.now(tz="UTC")
    first = min(res_debuts(now))
    end = int(now.timestamp()) + 2 * 86400  # l'heure du broker est en avance sur UTC
    rows = None
    for back in (21, 7, 1):  # on remonte avant le début du mois pour retrouver l'ouverture des trades ; moins loin si c'est trop long
        try:
            rows = bs_call("GET", f"/history/deals?from={int(first.timestamp()) - back * 86400}&to={end}") or []
            break
        except DemoError as e:
            if "range_too_large" not in str(e):
                raise
    if rows is None:
        raise DemoError("historique trop long pour le broker")
    opened, out = {}, []
    for d in rows:
        if d.get("type") in ("buy", "sell") and d.get("entry") == "in":
            o = opened.setdefault(d.get("position"), dict(c=d.get("comment"), cost=0.0, vol=0.0, prix=float(d.get("price") or 0)))
            o["cost"] += sum(float(d.get(k) or 0) for k in ("profit", "commission", "swap", "fee"))
            o["vol"] += float(d.get("volume") or 0)
    # risque de départ de chaque trade du bot ; un signal or = toutes ses positions ensemble (4 positions au SL = -1R)
    sls, risk = res_sl(cfg, compte), {}
    for pid, o in opened.items():
        o["kind"] = res_type(o["c"])
        o["tid"] = str(o["c"]).split(" ")[0] if o["kind"] == "or" else str(pid)
        sl = sls.get(str(pid))
        one = abs(o["prix"] - sl[0]) * o["vol"] * sl[1] if sl and o["kind"] != "main" else 0
        old_r = risk.get(o["tid"], 0.0)
        risk[o["tid"]] = old_r + one if one and old_r is not None else None
    for d in rows:
        if d.get("type") not in ("buy", "sell") or d.get("entry") not in ("out", "out_by", "inout"):
            continue
        o = opened.get(d.get("position"))
        part = min(float(d.get("volume") or 0) / o["vol"], 1.0) if o and o["vol"] else 0.0
        net = sum(float(d.get(k) or 0) for k in ("profit", "commission", "swap", "fee")) + (o["cost"] * part if o else 0.0)
        # heure du broker = New York + 7 h
        t = (pd.Timestamp(int(d["time_msc"]), unit="ms") - pd.Timedelta(hours=7)).tz_localize(NY, ambiguous=True, nonexistent="shift_forward").tz_convert(PARIS)
        kind, tid = (o["kind"], o["tid"]) if o else ("main", str(d.get("position")))
        out.append(dict(t=t, kind=kind, tid=tid, net=net, r=net / risk[tid] if risk.get(tid) else None))
    RES_CACHE[compte] = (time.time(), out)
    return out


def res_somme(deals, debut, kinds=None):
    """(net, nombre de trades, gagnants, net par stratégie, R par trade, R par stratégie). Les 3 ou 4 positions d'un signal or comptent pour un seul trade."""
    x = [d for d in deals if d["t"] >= debut and (kinds is None or d["kind"] in kinds)]
    par, tr, rt, rk = {}, {}, {}, {}
    for d in x:
        par[d["kind"]] = par.get(d["kind"], 0.0) + d["net"]
        tr[d["tid"]] = tr.get(d["tid"], 0.0) + d["net"]
        if d["r"] is not None:
            rt[d["tid"]] = rt.get(d["tid"], 0.0) + d["r"]
            rk[d["kind"]] = rk.get(d["kind"], 0.0) + d["r"]
    return sum(par.values()), len(tr), sum(v > 0 for v in tr.values()), par, rt, rk


def res_lignes(cfg, compte, solde=None, kinds=None):
    """Bloc « semaine / mois » d'un compte. Ne fait jamais échouer la réponse qui le contient."""
    try:
        with nas_env(compte):
            deals = res_deals(cfg, compte)
    except Exception as e:  # noqa: BLE001
        print(f"Résultats {compte} illisibles ({e})")
        return ["📅 Résultats de la semaine et du mois indisponibles pour l'instant"]
    now = pd.Timestamp.now(tz="UTC")
    sem, mois = res_debuts(now)
    out = []
    for nom, debut in (("Semaine", sem), (f"Mois ({MOIS_FR[mois.month - 1]})", mois)):
        net, n, win, par, rt, rk = res_somme(deals, debut, kinds)
        if not n:
            out.append(f"📅 {nom} : aucun trade terminé")
            continue
        total = net if kinds is None else res_somme(deals, debut)[0]
        base = solde - total if solde else 0
        out.append(f"📅 {nom} : *{usd(net)}*" + (f" ({100 * net / base:+.2f} %)" if base > 0 else "")
                   + f" · {n} trade{'s' if n > 1 else ''}, {win} gagnant{'s' if win > 1 else ''}")
        if rt:
            out.append(f"   ⚖️ {'Ratio' if len(rt) == n else 'Ratio des trades du bot'} : gagnés {rtxt(sum(v for v in rt.values() if v > 0))} · "
                       f"perdus {rtxt(sum(v for v in rt.values() if v < 0))} · net *{rtxt(sum(rt.values()))}*")
        if len(par) > 1:
            out.append("   " + " · ".join(f"{RES_NOMS[k]} {usd(par[k])}" + (f" ({rtxt(rk[k])})" if k in rk else "") for k in RES_NOMS if k in par))
    return out


def res_bilan(cfg):
    """Résultats réels des deux comptes, pour /bilan et le bilan automatique du vendredi."""
    out = []
    for c, nom, on in (("ftmo", "🏆 *FTMO*", ftmo_on), ("demo", "⚡ *Démo*", demo_on)):
        if on(cfg):
            try:
                with nas_env(c):
                    solde = float((ftmo_account(cfg) if c == "ftmo" else demo_account(cfg)).get("balance", 0))
            except Exception:  # noqa: BLE001
                solde = None
            out += [f"{nom}" + (f" · solde {usd(solde)[1:]}" if solde else "")] + res_lignes(cfg, c, solde)
    return "\n━━━━━━━━━━\n💼 *Résultats réels* (trades terminés, frais compris)\n" + "\n".join(out) if out else ""


def nas_status(cfg, state):
    """Réponse à /nasdaq."""
    d, n = nas_cfg(cfg), nas_state(state)
    out = [f"📈 *Nasdaq (US100)* · démo {'✅' if d['actif'] and demo_on(cfg) else '❌'} · FTMO {'✅' if 'ftmo' in nas_comptes(cfg) else '❌'}"]
    for c, nom in (("demo", "Démo"), ("ftmo", "FTMO")):
        out += ["", f"*{nom}* · lot par {d['palier_ftmo_usd' if c == 'ftmo' else 'palier_usd']:g} $"]
        if ftmo_on(cfg) if c == "ftmo" else demo_on(cfg):
            out += res_lignes(cfg, c, kinds=("RP", "VO", "OU"))
        for s, lab in NAS_NOM.items():
            tr = [t for t in n["trades"] if t["compte"] == c and t["strat"] == s]
            p = n["comptes"][c].get(s)
            out.append(f"• {lab} ({d['lot_par_palier'][s]:g}) : " + (f"{len(tr)} terminés, {sum(t['gain'] > 0 for t in tr)} gagnants, "
                       f"{usd(sum(t['gain'] * t['lot'] * t['contrat'] for t in tr))} ({rtxt(sum(t['gain'] / t['risque'] for t in tr))})" if tr else "aucun terminé")
                       + (f"\n   en cours : {'BUY' if p['dir'] == 1 else 'SELL'} {p['lot']:g} lot à {pxr(p['entree'])}, SL {pxr(p['sl'])}" if p else ""))
    by = {}
    for t in n["trades"]:
        if t.get("note"):
            by.setdefault(t["note"], []).append(t["gain"] / t["risque"])
    if by:
        out += ["", "🧠 Par note de Claude : " + " · ".join(f"{k}/10 : {len(v)} trades, {np.mean(v):+.2f}R" for k, v in sorted(by.items()))]
    return "\n".join(out + ["_Semaine et mois : résultats réels du broker. Le reste est estimé, hors frais._"])


def nas_test(cfg, state):
    """Bilan de santé pour /test : symboles, bougies, vote et note de Claude sur un FAUX signal. Aucun ordre."""
    n, lignes, res = nas_state(state), [], None
    for c in nas_comptes(cfg):
        with nas_env(c):
            info = ftmo_account(cfg) if c == "ftmo" else demo_account(cfg)
            sym = nas_symbol(n, c)
            spec = mapi({}, "GET", f"/symbols/{urllib.parse.quote(sym)}/specification") or {}
            d1 = nas_bars(sym, "D1", 300)
            solde = float(info.get("balance", 0))
            old = d1.iloc[:-1]
            sig = dict(strat="repli", dir=1, info="FAUX signal pour le test", entree=float(d1["Close"].iloc[-1]))
            sig["risque"] = 1.5 * float(rma(true_range(old), 20).iloc[-1])
            sig["sl"] = sig["entree"] - sig["risque"]
            lots = [nas_lots(nas_cfg(cfg), c, s, solde, spec) for s in NAS_NOM]
            if c == "ftmo":
                lots[0] = (min(lots[0][0], np.floor(100 * ftmo_cfg(cfg)["perte_max_signal_usd"] / (sig["risque"] * lots[0][1])) / 100), lots[0][1])
            lignes.append(f"{'🏆 *FTMO*' if c == 'ftmo' else '⚡ *Démo*'} · {sym.replace('_', ' ')} · solde {money0(solde)}\n   lots : "
                          + " / ".join(f"{a[0]:g}" for a in lots) + f" · perte au SL du faux signal : {money0(sig['risque'] * lots[0][0] * lots[0][1])}")
            if res is None:
                sig["votes"], ctx = nas_contexte(sym, d1, pd.Timestamp.now(tz="UTC"), 1)
                res = (sig, ctx)
    if res is None:
        return "désactivé"
    verdict, err = nas_note(cfg, state, *res)
    send("🧪 *FAUX signal Nasdaq : aucun ordre passé*\n\n" + nas_message(res[0], lignes, verdict, err, test=True))
    if verdict is None:
        raise DemoError(f"note de Claude indisponible ({err})")
    return f"{', '.join(n['symboles'][c] for c in nas_comptes(cfg))} · vote {sum(res[0]['votes'])}/5 · note {verdict['note']}/10 sur un faux signal"


# ───────────────────────────── messages (en français) ─────────────────────────────
def px(p):
    return f"{p:,.2f}".replace(",", " ")


def pxr(p):
    """Prix arrondi au dollar, sans séparateur (format des messages PRÉVISION : 3715)."""
    return f"{p:.0f}"


def usd(d):
    return f"{d:+,.2f} $".replace(",", " ")


def rtxt(r):
    return f"{r:+.2f}R"


def hhmm(ts):
    return ts.tz_convert(PARIS).strftime("%d/%m %H:%M")


METHOD_LABEL = {"confluence": "Confluence Pro", "ob": "Order block (SMC)", "ict": "ICT (liquidité + FVG)", "carnet": "Carnet d'ordre",
                "tendance": "Tendance H1", "news": "⚡ News trade"}
CHECK_LABELS = {
    "confluence": ["Tendance UT sup.", "EMA 50/200", "ADX", "RSI", "Volume"],
    "tendance": VOTE_LABELS,
}
METHOD_HELP = {
    "confluence": "indicateur Confluence Pro en 30m : tendance UT supérieure, EMA 50/200, ADX, RSI et volume, déclenché par un pullback, une cassure ou la cassure du range d'ouverture",
    "tendance": "suivi de tendance en 1h : cassure de 20 bougies, repli sur l'EMA 20, cassure ou prise de liquidité du plus "
                "haut/bas de la veille ; SL à 2 ATR",
}


def method_of(t):
    return t.get("method", "confluence")


def tid_of(tf, method, opened):
    """Identifiant d'un trade : on garde l'ancien format pour Confluence (compatibilité avec state.json)."""
    return f"{tf}|{opened.isoformat()}" if method == "confluence" else f"{tf}|{method}|{opened.isoformat()}"


def sig_name(t, tf):
    return f"{'ACHAT' if t['dir'] == 1 else 'VENTE'} {tf} · {METHOD_LABEL[method_of(t)]}"


def trigger_txt(trig):
    if trig == "Pullback":
        return "Pullback"
    if trig == "Breakout":
        return "Cassure"
    return trig.replace("ORB", "Cassure du range d'ouverture")


def position_size(t, cfg):
    """Budget Manager : lots entiers (pas de `lot_step`) qui tiennent dans le risque max par trade."""
    risk_usd = cfg["account_size"] * cfg["risk_percent"] / 100
    oz_per_lot = cfg.get("oz_per_lot", 100)
    step = cfg.get("lot_step", 0.01)
    oz = risk_usd / t["risk"]
    lots = round(np.floor(oz / oz_per_lot / step + 1e-9) * step, 4)
    loss = lots * oz_per_lot * t["risk"]
    return dict(risk_usd=risk_usd, oz=oz, lots=lots, loss=loss,
                min_lot=cfg.get("min_lot", 0.01), min_loss=cfg.get("min_lot", 0.01) * oz_per_lot * t["risk"])


TIER_LABEL = {"PRENDRE": "✅ *À PRENDRE*", "PRESQUE": "🟡 *PRESQUE VALIDE*", "RISQUE_IA": "🟠 *RISQUÉ*",
              "EVITER": "🚫 *NON VALIDÉ*", "TAILLE": "⚠️ *TROP GROS POUR TON COMPTE*"}


def tier_of(note, cfg):
    """Note de Claude (qualité du trade /10) → niveau : 9-10 à prendre, 8 presque valide, 7 risqué, sinon non validé."""
    if note >= cfg.get("ai_take_min", 9):
        return "PRENDRE"
    if note >= cfg.get("ai_almost_min", 8):
        return "PRESQUE"
    return "RISQUE_IA" if note >= cfg.get("ai_risky_min", 7) else "EVITER"


def stars_of(t, verdict=None):
    """Note du setup sur 5 étoiles : note de Claude /10 → /5 (par pas de 0,5), sinon score de la méthode."""
    if verdict:
        v = round(verdict.get("note", 0)) / 2
    else:
        v = float(t.get("score", 0))
    return max(0.5, min(5.0, round(v * 2) / 2))


def entry_zone(t, cfg):
    """Zone d'entrée : du prix du signal vers le SL, sur `entry_zone_r` × 1R (0,3 R par défaut)."""
    e, w = t["entry"], cfg.get("entry_zone_r", 0.3) * t["risk"]
    return (e, e + w) if t["dir"] == -1 else (e - w, e)


# ───────────────────────────── solde et lot de chaque compte, dans les annonces ─────────────────────────────
# Même calcul que `executer` : ce qui est affiché est ce que le bouton passerait à cet instant.
LUS = {}  # lectures des comptes, gardées 60 s pour ne pas interroger le broker plusieurs fois par annonce


def comptes_lignes(t, tf, cfg):
    """Bloc « lot par compte » d'une annonce ; liste vide si aucun compte n'est relié."""
    out, state = [], DEMO["state"]
    for c, m in COMPTES.items():
        if state is None or not compte_actif(cfg, state, c):
            continue
        try:
            with compte_env(c):
                if c not in LUS or time.time() - LUS[c][0] > 60:
                    info = lire_compte(c)
                    sym, spec = fiche(state, c, "or")
                    LUS[c] = (time.time(), info, spec, *cotation(sym))
                _, info, spec, bid, ask = LUS[c]
                n, lot, perte, why = plan_or(cfg, state, c, t, tf, info, spec, bid, ask)
            out.append(f"{m['titre']} · solde {argent(info['solde'], info)}\n   " + (f"👉 {n} × {lot_txt(lot)} lot · perte au SL : {argent(perte, info)}" if n else "")
                       + (("\n   " if n else "") + f"🚫 Non pris : {why}" if why else ""))
        except DemoError as e:
            print(f"Compte {c} illisible pour l'annonce ({e})")
            out.append(f"{m['titre']} : solde indisponible pour l'instant")
    return ["", "💼 *Lot par compte* (recalculé au clic)"] + out if out else []


def format_signal(t, tf, cfg, verdict=None, note="", status=""):
    """Message de trade au format « PRÉVISION » (court), aussi pour les trades non validés (`status` en tête)."""
    sym = cfg.get("symbol_name", "XAUUSD")
    lo, hi = entry_zone(t, cfg)
    st = stars_of(t, verdict)
    st_txt = f"{st:g}".replace(".", ",")
    ps = position_size(t, cfg)
    try:
        comptes = comptes_lignes(t, tf, cfg)
    except Exception as e:  # noqa: BLE001
        comptes = []  # une annonce part toujours, même sans cette partie
        print(f"Lot par compte impossible ({e})")
    lines = ([status, ""] if status else []) + [
        f"{'🟢' if t['dir'] == 1 else '🔴'} *PRÉVISION {'BUY' if t['dir'] == 1 else 'SELL'} {sym} (Gold)*",
        "",
        f"Zone d’entrée : {np.floor(lo):.0f} - {np.ceil(hi):.0f}",  # arrondie vers l'extérieur
        "",
        f"🎯 TP1 : {pxr(t['tp1'])} (+{cfg['tp1_r']:g}R)",
        "",
        f"🎯 TP2 : {pxr(t['tp2'])} (+{cfg['tp2_r']:g}R)",
        "",
    ]
    if t.get("has_tp3", True):
        lines += [f"🎯 TP3 : {pxr(t['tp3'])} (+{cfg['tp3_r']:g}R)", ""]
    lines += [
        "🎯 TP4 : Ouvert + Swing",
        "",
        f"✋ SL : {pxr(t['sl0'])} (-1R)",
        "",
        f"Setup {st_txt} ⭐️",
        "",
        f"_{METHOD_LABEL[method_of(t)]} · {tf}"
        + ("_" if comptes else f" · {ps['lots']:.2f} lot_" if ps["lots"] >= ps["min_lot"] - 1e-9 else f" · < {ps['min_lot']:.2f} lot_"),
    ]
    if t.get("votes"):
        lines.append(vote_line(t["votes"]) if method_of(t) != "news" else "🗳️ Stratégies de fond (pour info) : "
                     + " · ".join(("✅" if ok else "❌") + lab for ok, lab in zip(t["votes"], VOTE_LABELS)))
    if t.get("news"):
        lines += [f"📰 {t['news']}", "⚡ *News trade : fais attention.* Spread plus large, SL pouvant être sauté, retournement rapide possible."]
    if verdict:
        lines.append(f"🧠 {verdict.get('resume', '')}")
        if verdict.get("vigilance"):
            lines.append(f"⚠️ {verdict['vigilance']}")
        if verdict.get("lecon"):
            lines.append(f"📚 {verdict['lecon']}")
    if note:
        lines.append(note)
    if (SPOT["ok"] is False) if method_of(t) == "carnet" else (SPOT["hl_ok"] is False):
        lines.append("⚠️ Prix non calés sur l'or au comptant : décalage possible avec ton MT5.")
    return "\n".join(lines + comptes)


def format_event(ev, tf, cfg, source):
    t = ev.get("trade", {})
    sym = cfg.get("symbol_name", "XAUUSD")
    m = method_of(t) if t else "confluence"
    name = f"{sym} {tf} · {METHOD_LABEL[m]}"
    if ev["type"] == "entry":
        lng = t["dir"] == 1
        ps = position_size(t, cfg)
        risk_usd = ps["risk_usd"]
        labels = CHECK_LABELS[m]
        checks = " ".join(("✅" if ok else "❌") + lab for ok, lab in zip(t["checks"], labels))
        e = t["entry"]
        lines = [
            f"{'🟢 *ACHAT*' if lng else '🔴 *VENTE*'} {sym} {tf} — score {t['score']}/5",
            f"🧭 Méthode : *{METHOD_LABEL[m]}*",
            f"Signal : {trigger_txt(t['trigger'])} · "
            + (f"lecture du carnet {hhmm(pd.Timestamp.now(tz='UTC'))}" if m == "carnet" else f"bougie clôturée {hhmm(ev['time'])}"),
        ]
        if t.get("detail"):
            lines.append(t["detail"])
        lines += [
            f"Entrée : {px(e)}",
            f"SL : {px(t['sl0'])}  ({usd(t['sl0'] - e)} · -1R)",
            f"TP1 : {px(t['tp1'])}  ({usd(t['tp1'] - e)} · +{cfg['tp1_r']:g}R · fermer {cfg['tp1_percent']} %)",
            f"TP2 : {px(t['tp2'])}  ({usd(t['tp2'] - e)} · +{cfg['tp2_r']:g}R · fermer {cfg['tp2_percent']} %)",
        ]
        if t["has_tp3"]:
            lines.append(f"TP3 : {px(t['tp3'])}  ({usd(t['tp3'] - e)} · +{cfg['tp3_r']:g}R · fermer le reste)")
        if abs(t["stop"] - t["sl0"]) > 1e-9:
            lines.append(f"➡️ SL actuel (déjà déplacé) : {px(t['stop'])}")
        if ps["lots"] >= ps["min_lot"] - 1e-9:
            size_txt = (f"Taille : *{ps['lots']:.2f} lot* ({ps['lots'] * cfg.get('oz_per_lot', 100):.0f} oz) · "
                        f"perte si SL : {ps['loss']:.2f} $ (max {risk_usd:.2f} $ = {cfg['risk_percent']:g} %)")
        else:
            size_txt = (f"Taille : < {ps['min_lot']:.2f} lot · même {ps['min_lot']:.2f} lot perdrait "
                        f"{ps['min_loss']:.2f} $ au SL (max {risk_usd:.2f} $)")
        lines += [
            size_txt,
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
        if ev["kind"] == "stop":
            return f"{head} = *-1R*\n{ref}\n🏁 Trade terminé : plus de message sur ce trade."
        best = 3 if ev["kind"] == "tp3" else 2 if t["hit2"] else 1
        return (f"{head}\n{ref}\nMeilleur objectif atteint : *TP{best} = +{cfg[f'tp{best}_r']:g}R* · résultat avec sorties "
                f"partielles : *{rtxt(t['realized'])}*\n🏁 Trade terminé : plus de message sur ce trade.")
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


# ── calage sur l'or au comptant ──
# PAXG (or tokenisé) cote plusieurs dollars à côté du XAUUSD des courtiers. À chaque passage, on mesure l'écart avec
# une cotation XAU/USD au comptant et on l'ajoute à tous les prix Kraken : mêmes signaux, mais prix à l'échelle de MT5.
SPOT_URL = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD"
SPOT = {"shift": 0.0, "ok": None, "txt": "", "hl": 0.0, "hl_ok": None, "hl_txt": "", "bid": None, "ask": None}  # ok : None = pas encore mesuré


def spot_quote():
    """Cotation (bid, ask) de l'or au comptant. Les bougies MT5 sont tracées sur le BID."""
    req = urllib.request.Request(SPOT_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        rows = json.loads(resp.read().decode())
    now = time.time()
    ps = [p for q in rows if now - q["ts"] / 1000 < 120 for p in q["spreadProfilePrices"]]
    if not ps:
        raise RuntimeError("cotation au comptant trop ancienne")
    return float(np.median([p["bid"] for p in ps])), float(np.median([p["ask"] for p in ps]))


def paxg_mid():
    q = next(iter(kraken_public("Ticker", {"pair": "PAXGUSD"}).values()))
    return (float(q["a"][0]) + float(q["b"][0])) / 2


def hl_post(body):
    req = urllib.request.Request("https://api.hyperliquid.xyz/info", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def hl_mid():
    return float(hl_post({"type": "allMids", "dex": "xyz"})["xyz:GOLD"])


def update_spot_shift(state):
    """Cale chaque source sur l'or au comptant (XAUUSD des courtiers). Garde la médiane des écarts des 30 dernières
    minutes ; si la cotation manque, reprend le dernier écart connu (72 h max, pour couvrir le week-end)."""
    now = time.time()
    SPOT.update(bid=None, ask=None)
    bid, err0 = None, ""
    try:
        bid, SPOT["ask"] = spot_quote()
        SPOT["bid"] = bid
    except Exception as e:  # noqa: BLE001
        err0 = str(e)
    for key, shift, ok, txt, mid_fn, name in (("calage", "shift", "ok", "txt", paxg_mid, "PAXG"),
                                              ("calage_hl", "hl", "hl_ok", "hl_txt", hl_mid, "GOLD")):
        hist = [h for h in state.get(key, []) if now - h[0] < 72 * 3600]
        err = err0
        if bid is not None:
            try:
                mid = mid_fn()
                gap = bid - mid
                if abs(gap) > 0.03 * mid:
                    raise RuntimeError(f"écart anormal ({gap:+.2f} $)")
                hist.append([round(now), round(gap, 2)])
            except Exception as e:  # noqa: BLE001
                err = str(e)
        hist = hist[-12:]
        state[key] = hist
        if not hist:
            SPOT.update({shift: 0.0, ok: False, txt: "non calé sur l'or au comptant"})
            print(f"Calage {name} : impossible ({err}), prix bruts")
            continue
        recent = [g for t_, g in hist if now - t_ < 30 * 60] or [hist[-1][1]]
        SPOT.update({shift: float(np.median(recent)), ok: True})
        SPOT[txt] = f"calé sur XAUUSD au comptant {SPOT[shift]:+.2f} $"
        print(f"Calage {name} : {SPOT[shift]:+.2f} $" + (f" (dernier écart connu : {err})" if err else f" · mesure {hist[-1][1]:+.2f} $"))


HL_DAYS = {"5m": 16, "15m": 50, "30m": 100, "1h": 205}


def fetch_hyperliquid(tf):
    """Contrat GOLD (xyz) d'Hyperliquid : suit l'or au comptant à moins d'un dollar ou deux, avec la vraie amplitude et un long
    historique (5 000 bougies). Plus fidèle à MT5 que PAXG, qui réagit avec retard."""
    now = int(time.time() * 1000)
    rows = hl_post({"type": "candleSnapshot", "req": {"coin": "xyz:GOLD", "interval": tf,
                                                      "startTime": now - HL_DAYS[tf] * 86400000, "endTime": now}})
    if len(rows) < 300:
        raise RuntimeError(f"historique trop court ({len(rows)} bougies)")
    if now - rows[-1]["t"] > 3 * TIMEFRAMES[tf][3].total_seconds() * 1000 + 600000:
        raise RuntimeError("bougies trop anciennes")
    df = pd.DataFrame({k: [float(r[c]) for r in rows] for k, c in
                       (("Open", "o"), ("High", "h"), ("Low", "l"), ("Close", "c"), ("Volume", "v"))},
                      index=pd.to_datetime([r["t"] for r in rows], unit="ms", utc=True))
    df[["Open", "High", "Low", "Close"]] += SPOT["hl"]
    return df


PRICE_KEYS = ("entry", "stop", "sl0", "tp1", "tp2", "tp3")
KRAKEN_INTERVAL = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}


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
    df = df.astype(float)
    df[["Open", "High", "Low", "Close"]] += SPOT["shift"]
    df.attrs["paxg"] = True
    return df


def fetch(tf, cfg):
    pref = cfg.get("data_source", "auto")
    order = ["hyperliquid", "kraken", "yahoo", "binance"]
    if pref in order:
        order = [pref] + [s for s in order if s != pref]
    last_err = None
    for src in order:
        try:
            if src == "hyperliquid":
                return fetch_hyperliquid(tf), "Hyperliquid GOLD (temps réel" + (f", {SPOT['hl_txt']}" if SPOT["hl_txt"] else "") + ")"
            if src == "binance":
                return fetch_binance(tf), "Binance XAUUSDT (temps réel)"
            if src == "kraken":
                return fetch_kraken(tf), "Kraken PAXG/USD (temps réel" + (f", {SPOT['txt']}" if SPOT["txt"] else "") + ")"
            return fetch_yahoo(tf), "Yahoo GC=F (retardé)"
        except Exception as e:  # noqa: BLE001
            print(f"{tf} : source {src} indisponible ({e})")
            last_err = e
    raise RuntimeError(f"aucune source de données ({last_err})")


def spot_open_mask(idx):
    """Heures d'ouverture de l'or au comptant : dim. 18:00 → ven. 17:00 (New York), pause 17:00-18:00 chaque jour."""
    ny = idx.tz_convert(NY)
    wd, h = ny.day_of_week, ny.hour
    closed = (wd == 5) | ((wd == 4) & (h >= 17)) | ((wd == 6) & (h < 18)) | ((wd <= 3) & (h == 17))
    return ~np.asarray(closed)


def prepare(df, tf):
    now = pd.Timestamp.now(tz="UTC")
    paxg = df.attrs.get("paxg", False)
    df = df[(df.index + TIMEFRAMES[tf][3]) <= now]  # seulement les bougies clôturées
    df = df[spot_open_mask(df.index)]  # comme le graphique XAUUSD de ton broker
    df.attrs["paxg"] = paxg
    return df



# ───────────────────────────── contexte de marché pour l'analyse ─────────────────────────────
def session_name(ts):
    p = ts.tz_convert(PARIS)
    h = p.hour + p.minute / 60
    if h < 8:
        return "Asie (volatilité faible en général)"
    if h < 14.5:
        return "Londres"
    if h < 17.5:
        return "Londres + New York (chevauchement, la plus active)"
    if h < 22:
        return "New York"
    return "Fin de New York (liquidité faible)"


def ny_day(idx):
    """Jour de trading de l'or : commence à 18:00 New York la veille."""
    return np.asarray((idx.tz_convert(NY) + pd.Timedelta(hours=6)).date)


def swing_levels(df, n=100, k=3):
    d = df.iloc[-n:]
    hi, lo = d["High"], d["Low"]
    piv_hi = hi[(hi == hi.rolling(2 * k + 1, center=True).max())].dropna()
    piv_lo = lo[(lo == lo.rolling(2 * k + 1, center=True).min())].dropna()
    return piv_hi, piv_lo


def resample_ohlc(df, rule):
    return df.resample(rule, label="left", closed="left").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    ).dropna(subset=["Close"])


def trend_text(close, fast=50, slow=200):
    if len(close) < slow // 2:
        return "historique insuffisant"
    ef, es = ema(close, fast).iloc[-1], ema(close, slow).iloc[-1]
    slope = ema(close, fast).iloc[-1] - ema(close, fast).iloc[-6]
    side = "haussière" if ef > es and close.iloc[-1] > ef else "baissière" if ef < es and close.iloc[-1] < ef else "neutre / range"
    return f"{side} (EMA{fast} {px(ef)}, EMA{slow} {px(es)}, pente EMA{fast} {slope:+.2f} $ sur 5 bougies)"


def candle_reading(df, d):
    """Steve Nison : figure de bougies japonaises sur les dernières bougies, et si elle confirme le sens du trade."""
    if len(df) < 4:
        return "historique insuffisant"
    o, h, l, c = (df[k].iloc[-3:].to_numpy() for k in ("Open", "High", "Low", "Close"))
    rng = max(h[-1] - l[-1], 1e-9)
    body = abs(c[-1] - o[-1])
    up_w, lo_w = h[-1] - max(o[-1], c[-1]), min(o[-1], c[-1]) - l[-1]
    found = []  # (nom, sens) : +1 haussier, -1 baissier, 0 indécision
    if c[-1] > o[-1] and c[-2] < o[-2] and c[-1] >= o[-2] and o[-1] <= c[-2]:
        found.append(("avalement haussier", 1))
    if c[-1] < o[-1] and c[-2] > o[-2] and c[-1] <= o[-2] and o[-1] >= c[-2]:
        found.append(("avalement baissier", -1))
    if lo_w >= 2 * body and up_w <= 0.35 * rng:
        found.append(("marteau / pin bar haussière (mèche basse rejetée)", 1))
    if up_w >= 2 * body and lo_w <= 0.35 * rng:
        found.append(("étoile filante / pin bar baissière (mèche haute rejetée)", -1))
    if body <= 0.1 * rng:
        found.append(("doji (indécision)", 0))
    b1 = abs(c[-2] - o[-2])
    if c[-3] < o[-3] and b1 <= 0.35 * abs(c[-3] - o[-3]) and c[-1] > o[-1] and c[-1] > (o[-3] + c[-3]) / 2:
        found.append(("étoile du matin", 1))
    if c[-3] > o[-3] and b1 <= 0.35 * abs(c[-3] - o[-3]) and c[-1] < o[-1] and c[-1] < (o[-3] + c[-3]) / 2:
        found.append(("étoile du soir", -1))
    if h[-1] <= h[-2] and l[-1] >= l[-2]:
        found.append(("inside bar (compression)", 0))
    if not found:
        side = "haussière" if c[-1] > o[-1] else "baissière" if c[-1] < o[-1] else "neutre"
        return f"aucune figure nette · dernière bougie {side}, corps = {body / rng * 100:.0f} % de son range"
    txt = []
    for name, s_ in found:
        verdict = "CONFIRME le trade" if s_ == d else "CONTRE le trade" if s_ == -d else "neutre"
        txt.append(f"{name} → {verdict}")
    return " ; ".join(txt)


def structure_text(df, d):
    """Livermore « ligne de moindre résistance » / Murphy : suite de sommets et de creux récents."""
    ph, pl = swing_levels(df, n=120)
    if len(ph) < 2 or len(pl) < 2:
        return "pas assez de sommets/creux récents"
    hh, hl = ph.iloc[-1] > ph.iloc[-2], pl.iloc[-1] > pl.iloc[-2]
    if hh and hl:
        s_, txt = 1, "haussière (sommets et creux de plus en plus hauts)"
    elif not hh and not hl:
        s_, txt = -1, "baissière (sommets et creux de plus en plus bas)"
    else:
        s_, txt = 0, "mixte (range ou retournement en cours)"
    return txt + (" → dans le sens du trade" if s_ == d else " → CONTRE le trade" if s_ == -d else "")


def losing_streak(state):
    """Nombre de pertes d'affilée sur les derniers trades réellement envoyés (« à prendre »)."""
    n = 0
    for j in reversed(state.get("journal", [])):
        if not j.get("ok"):
            continue
        if j["r"] < -1e-4:
            n += 1
        else:
            break
    return n


def market_context(df, x, t, tf, news, extra="", plan="", streak=0):
    e, risk = t["entry"], t["risk"]
    last = df.index[-1]
    days = ny_day(df.index)
    today = days[-1]
    prev_mask = np.asarray(days < today, dtype=bool)
    lines = []

    def lvl(name, price):
        if price is None or np.isnan(price):
            return
        lines.append(f"- {name} : {px(price)} (distance {usd(price - e)}, soit {(price - e) / risk:+.2f}R)")

    lines.append(f"Heure de la bougie signal : {hhmm(last)} (Paris) · session : {session_name(last)}")
    if prev_mask.any():
        prev_day = max(d for d in days[prev_mask])
        pd_df = df[np.asarray(days == prev_day, dtype=bool)]
        lvl("Plus haut d'hier", pd_df["High"].max())
        lvl("Plus bas d'hier", pd_df["Low"].min())
        lvl("Clôture d'hier", pd_df["Close"].iloc[-1])
    td = df[np.asarray(days == today, dtype=bool)]
    if len(td):
        lvl("Plus haut du jour", td["High"].max())
        lvl("Plus bas du jour", td["Low"].min())
        lvl("Ouverture du jour", td["Open"].iloc[0])
        asia = td[td.index.tz_convert(PARIS).hour < 8]
        if len(asia):
            lvl("Haut du range Asie", asia["High"].max())
            lvl("Bas du range Asie", asia["Low"].min())
    for step in (10, 50, 100):
        below, above = np.floor(e / step) * step, np.ceil(e / step) * step
        lines.append(f"- Chiffres ronds ({step} $) : {px(below)} en dessous, {px(above)} au-dessus")
    ph, pl = swing_levels(df)
    above = sorted(v for v in ph.values if v > e)[:3]
    below = sorted((v for v in pl.values if v < e), reverse=True)[:3]
    lines.append("- Sommets récents au-dessus : " + (", ".join(f"{px(v)} ({(v - e) / risk:+.1f}R)" for v in above) or "aucun"))
    lines.append("- Creux récents en dessous : " + (", ".join(f"{px(v)} ({(v - e) / risk:+.1f}R)" for v in below) or "aucun"))

    atr = x["atr"].iloc[-1]
    atr_rank = (x["atr"].iloc[-200:] < atr).mean() * 100
    row = x.iloc[-1]
    lines += [
        f"ATR({tf}) : {atr:.2f} $ (plus élevé que {atr_rank:.0f} % des 200 dernières bougies) · risque du trade = {risk / row['atrSL']:.2f} ATR du vrai XAUUSD (ATR réel estimé {row['atrSL']:.2f} $)",
        f"RSI : {row['rsi']:.1f} · ADX : {row['adx']:.1f} (DI+ {row['diP']:.1f} / DI- {row['diM']:.1f})",
        f"Écart du prix à l'EMA21 : {(e - row['emaF']) / atr:+.2f} ATR",
        f"Tendance {tf} : {trend_text(df['Close'])}",
        f"Bougies japonaises (Nison) : {candle_reading(df, t['dir'])}",
        f"Structure {tf} (Livermore, ligne de moindre résistance) : {structure_text(df, t['dir'])}",
    ]
    if tf in ("1m", "5m"):
        lines.append(f"Tendance 15m : {trend_text(resample_ohlc(df, '15min')['Close'])}")
    lines.append(f"Tendance 1h : {trend_text(resample_ohlc(df, '1h')['Close'], 20, 50)}")
    if t.get("votes"):
        lines.append("\nVote des stratégies de fond sur ce trade : "
                     + " · ".join(f"{lab} : {'oui' if ok else 'NON'}" for ok, lab in zip(t["votes"], VOTE_LABELS)))
        lines.append(f"Range du jour : {row['usedR']:.2f} × l'ATR journalier ({row['dATR']:.1f} $) · ADX 1h : {row['adxH1']:.0f}")
    if plan:
        lines.append("\n" + plan)
    if streak:
        lines.append(f"\nDiscipline : les {streak} derniers trades « à prendre » ont été perdants d'affilée.")
    if t.get("news") or NEWS_NOW:
        lines.append("\nNEWS EN COURS : " + (NEWS_NOW.get("text") or t["news"]))
    lines.append("\nAnnonces économiques USD (heure de Paris) :")
    lines += news or ["- aucune annonce importante trouvée (ou calendrier indisponible)"]
    lines.append("\nTitres de presse récents sur l'or (Yahoo Finance, des pistes, pas des faits vérifiés) :")
    lines += gold_headlines() or ["- aucun titre trouvé (ou flux indisponible)"]
    if extra:
        lines.append("\n" + extra.replace("*", ""))

    tail = df.iloc[-40:]
    csv = "\n".join(
        f"{i.tz_convert(PARIS).strftime('%H:%M')},{r.Open:.2f},{r.High:.2f},{r.Low:.2f},{r.Close:.2f},{r.Volume:.0f}"
        for i, r in tail.iterrows()
    )
    lines.append(f"\n40 dernières bougies {tf} (heure Paris,open,high,low,close,volume) :\n{csv}")
    return "\n".join(lines)


# ───────────────────────────── calendrier économique (gratuit) ─────────────────────────────
_NEWS_CACHE = {"t": 0, "rows": []}


def fetch_news():
    if time.time() - _NEWS_CACHE["t"] < 1800:
        return _NEWS_CACHE["rows"]
    rows = []
    try:
        req = urllib.request.Request(
            "https://nfs.faireconomy.media/ff_calendar_thisweek.json", headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            rows = json.loads(r.read().decode())
    except Exception as e:  # noqa: BLE001
        print(f"Calendrier économique indisponible ({e})")
    _NEWS_CACHE.update(t=time.time(), rows=rows)
    return rows


def news_around(ts, before_h=2, after_h=8):
    out, block = [], None
    for n in fetch_news():
        if n.get("country") != "USD" or n.get("impact") not in ("High", "Medium"):
            continue
        try:
            nt = pd.Timestamp(n["date"]).tz_convert("UTC")
        except Exception:  # noqa: BLE001
            continue
        delta_min = (nt - ts).total_seconds() / 60
        if -before_h * 60 <= delta_min <= after_h * 60:
            imp = "🔴 FORT" if n["impact"] == "High" else "🟠 moyen"
            when = f"dans {delta_min:.0f} min" if delta_min >= 0 else f"il y a {-delta_min:.0f} min"
            out.append(f"- {nt.tz_convert(PARIS).strftime('%a %H:%M')} {imp} : {n.get('title', '?')} ({when})")
            if n["impact"] == "High" and (block is None or abs(delta_min) < abs(block[1])):
                block = (n.get("title", "?"), delta_min)
    return out, block


# Chiffres officiels du Bureau of Labor Statistics : titre du calendrier -> (série, calcul, effet sur l'or d'un chiffre au-dessus
# des attentes). Un chiffre US plus fort (emploi, inflation) soutient le dollar et les taux : en général l'or baisse.
BLS = {"CPI m/m": ("CUSR0000SA0", "pct", -1), "Core CPI m/m": ("CUSR0000SA0L1E", "pct", -1), "PPI m/m": ("WPSFD4", "pct", -1),
       "Non-Farm Employment Change": ("CES0000000001", "diff", -1), "Average Hourly Earnings m/m": ("CES0500000003", "pct", -1),
       "Unemployment Rate": ("LNS14000000", "level", 1)}
NEWS_NOW = {}  # annonce à fort impact sortie il y a moins de `news_after_minutes`, mise à jour à chaque passage


def _num(v):
    import re
    m = re.search(r"[-+]?\d+(?:\.\d+)?", str(v or "").replace(",", ""))
    return float(m.group()) if m else None


def bls_series(ids, y0, y1):
    """Séries mensuelles officielles, la plus récente en premier : {série: [(année, "M11", valeur), ...]}."""
    body = json.dumps({"seriesid": ids, "startyear": str(y0), "endyear": str(y1)}).encode()
    req = urllib.request.Request("https://api.bls.gov/publicAPI/v1/timeseries/data/", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        res = json.loads(r.read().decode())["Results"]["series"]
    ok = lambda q: q["period"] != "M13" and _num(q["value"]) is not None
    return {q["seriesID"]: [(int(d["year"]), d["period"], float(d["value"])) for d in q["data"] if ok(d)] for q in res}


def bls_value(d, how):
    a, b = d[0][2], d[1][2]
    return round((a / b - 1) * 100, 1) if how == "pct" else round(a - b) if how == "diff" else a


def official_figures():
    """Derniers chiffres officiels publiés, pour l'analyse du soir."""
    try:
        y = pd.Timestamp.now(tz="UTC").year
        ser = bls_series([v[0] for v in BLS.values()], y - 1, y)
        out = [f"{t} : {bls_value(ser[i], how):g} ({ser[i][0][1][1:]}/{ser[i][0][0]})" for t, (i, how, _) in BLS.items() if len(ser.get(i, [])) > 1]
        return "Derniers chiffres officiels US (BLS) : " + " ; ".join(out) if out else ""
    except Exception as e:  # noqa: BLE001
        print(f"Chiffres BLS indisponibles ({e})")
        return ""


def published_figures(events, when):
    """Chiffres publiés par le BLS pour ces annonces. Retourne [(titre, publié, attendu, effet sur l'or)] ; liste vide si
    la série n'est pas encore à jour : on ne devine jamais un chiffre."""
    want = [(n["title"], _num(n.get("forecast")), *BLS[n["title"]]) for n in events if n.get("title") in BLS]
    want = [w for w in want if w[1] is not None]
    if not want:
        return []
    ref = (when.tz_convert(NY).tz_localize(None).normalize().replace(day=1) - pd.Timedelta(days=1))  # mois précédent
    out = []
    try:
        series = bls_series([w[2] for w in want], ref.year - 1, when.year)
        for title, fc, sid, how, eff in want:
            d = series.get(sid, [])
            if len(d) < 2 or d[0][:2] != (ref.year, f"M{ref.month:02d}"):
                continue
            val = bls_value(d, how)
            out.append((title, val, fc, 0 if abs(val - fc) < 1e-9 else eff * (1 if val > fc else -1)))
    except Exception as e:  # noqa: BLE001
        print(f"Chiffres BLS indisponibles ({e})")
    return out


def update_news(df5, cfg, state):
    """Cherche la dernière annonce USD à fort impact déjà sortie et en déduit un sens pour l'or :
    réaction du prix depuis l'annonce, confirmée ou contredite par le chiffre publié. Sens 0 = pas clair."""
    NEWS_NOW.clear()
    if df5 is None or not cfg.get("news_trades", True):
        return
    now = pd.Timestamp.now(tz="UTC")
    rel = {}
    for n in fetch_news():
        if n.get("country") != "USD" or n.get("impact") != "High":
            continue
        try:
            nt = pd.Timestamp(n["date"]).tz_convert("UTC")
        except Exception:  # noqa: BLE001
            continue
        if pd.Timedelta(0) <= now - nt <= pd.Timedelta(minutes=cfg.get("news_after_minutes", 60)):
            rel.setdefault(nt, []).append(n)
    if not rel:
        return
    when = max(rel)
    after, before = df5[df5.index >= when.floor("5min")], df5[df5.index < when.floor("5min")]
    if not len(after) or len(before) < 60:
        return
    atr15 = float(rma(true_range(resample_ohlc(before.iloc[-600:], "15min")), 14).iloc[-1])
    move = float(after["Close"].iloc[-1] - before["Close"].iloc[-1])
    first = float(after["Close"].iloc[0] - before["Close"].iloc[-1])
    cache = state.setdefault("news_chiffres", {})
    key = when.isoformat()
    figs = cache.get(key) or published_figures(rel[when], when)
    if figs:
        state["news_chiffres"] = {key: figs}
    fig = int(np.sign(sum(f[3] for f in figs)))
    react = int(np.sign(move)) if abs(move) >= 0.5 * atr15 else 0
    d = 0 if fig and react and fig != react else (react or fig)
    titles = " + ".join(dict.fromkeys(n.get("title", "?") for n in rel[when]))
    num = lambda v: f"{v:g}".replace(".", ",")
    ftxt = " ; ".join(f"{a} {num(b)} contre {num(c)} attendu" for a, b, c, _ in figs)
    w = {1: "hausse", -1: "baisse", 0: "pas de sens clair"}
    txt = (f"{titles} sorti à {when.tz_convert(PARIS).strftime('%H:%M')} : "
           + (f"{ftxt} → favorable à la {w[fig]} de l'or" if fig else f"{ftxt} → chiffres mitigés" if figs else "chiffre non vérifié par le bot, regarde le calendrier économique avant d'entrer")
           + f" ; prix {usd(move)} depuis l'annonce")
    NEWS_NOW.update(when=when, dir=d, fig=fig, known=bool(figs), react=react, first=first, atr15=atr15, text=txt, n5=len(after))
    print(f"News : {txt} · sens retenu : {w[d]}")


_HEADLINES_CACHE = {"t": 0, "rows": []}


def gold_headlines(hours=12, limit=6):
    """News Monitor : titres Yahoo Finance sur l'or (GC=F). Ce sont des pistes, pas des faits."""
    if time.time() - _HEADLINES_CACHE["t"] < 900:
        return _HEADLINES_CACHE["rows"]
    rows = []
    try:
        import email.utils
        import xml.etree.ElementTree as ET

        req = urllib.request.Request(
            "https://feeds.finance.yahoo.com/rss/2.0/headline?s=GC%3DF&region=US&lang=en-US",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            root = ET.fromstring(r.read())
        now = pd.Timestamp.now(tz="UTC")
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            try:
                when = pd.Timestamp(email.utils.parsedate_to_datetime(it.findtext("pubDate"))).tz_convert("UTC")
            except Exception:  # noqa: BLE001
                continue
            if title and now - when <= pd.Timedelta(hours=hours):
                rows.append((when, title))
        rows = [f"- {w.tz_convert(PARIS).strftime('%d/%m %H:%M')} : {ti}" for w, ti in sorted(rows, reverse=True)[:limit]]
    except Exception as e:  # noqa: BLE001
        print(f"Titres de presse indisponibles ({e})")
    _HEADLINES_CACHE.update(t=time.time(), rows=rows)
    return rows


# ───────────────────────────── Time Machine (rejoue le trade avant de le prendre) ─────────────────────────────
def time_machine(df, t, tf, cfg, events):
    """1) Monte Carlo : rejoue les prochaines heures `tm_simulations` fois, chaque bougie tirée au hasard parmi les
    bougies passées du même moment de la journée (± `tm_window_minutes`), et compte qui est touché en premier :
    TP1/TP2/TP3 ou le SL d'origine. Une bougie qui touche les deux compte comme SL (prudence).
    2) Historique : les signaux passés de même sens sur cette unité de temps, et leur résultat."""
    lng = t["dir"] == 1
    bar = TIMEFRAMES[tf][3]
    hours = cfg.get("tm_horizon_hours", 8)
    steps = max(1, int(hours * 3600 / bar.total_seconds()))
    n_sims = int(cfg.get("tm_simulations", 10000))
    win = cfg.get("tm_window_minutes", 60)
    res = dict(n_sims=n_sims, hours=hours, mc=None, hist=None, hist_trig=None)

    d = df[df.index < t["opened"]]  # seulement le passé, jamais la suite réelle
    if len(d) > 60:
        prev_c = d["Close"].values[:-1]
        hr = d["High"].values[1:] / prev_c
        lr = d["Low"].values[1:] / prev_c
        cr = d["Close"].values[1:] / prev_c
        ok = np.asarray((d.index[1:] - d.index[:-1]) == bar)  # pas de trou (pause, week-end)
        tod = np.asarray(d.index[1:].hour * 60 + d.index[1:].minute)
        t0 = t["opened"] + bar  # 1re bougie après la clôture de la bougie signal
        slot_tod = np.asarray([((t0 + k * bar).hour * 60 + (t0 + k * bar).minute) for k in range(steps)])
        pools = []
        for st in slot_tod:
            dist = np.abs(tod - st)
            dist = np.minimum(dist, 1440 - dist)
            p = np.flatnonzero(ok & (dist <= win))
            pools.append(p if len(p) >= 5 else np.flatnonzero(ok))
        rng = np.random.default_rng(int(t["opened"].timestamp()) % (2 ** 32))
        pick = np.column_stack([rng.choice(p, size=n_sims) for p in pools])
        path = t["entry"] * np.cumprod(cr[pick], axis=1)
        before = np.column_stack([np.full(n_sims, t["entry"]), path[:, :-1]])
        hi, lo = before * hr[pick], before * lr[pick]

        def first(mask):
            return np.where(mask.any(axis=1), mask.argmax(axis=1), steps + 1)

        sl_at = first(lo <= t["sl0"]) if lng else first(hi >= t["sl0"])
        out, tp_at = {}, {}
        for k in ("tp1", "tp2", "tp3"):
            tp_at[k] = first(hi >= t[k]) if lng else first(lo <= t[k])
            out[k] = float(np.mean(tp_at[k] < sl_at))
        out["sl"] = float(np.mean((sl_at <= steps) & (sl_at <= tp_at["tp1"])))
        out["none"] = max(0.0, 1.0 - out["tp1"] - out["sl"])
        out["days"] = (d.index[-1] - d.index[0]).total_seconds() / 86400
        out["pool"] = int(np.median([len(p) for p in pools]))
        res["mc"] = out

    past = [e["trade"] for e in events
            if e["type"] == "exit" and e["trade"]["dir"] == t["dir"] and e["trade"]["opened"] < t["opened"]
            and vote_passes(e["trade"].get("votes") or [True] * 5, cfg)]  # seulement les signaux du même type : validés par le vote

    def stats(trades):
        if not trades:
            return None
        n = len(trades)
        tp1 = sum(1 for p in trades if p["hit1"])
        return dict(n=n, tp1=tp1, sl=n - tp1, avg=float(np.mean([p["realized"] for p in trades])),
                    net=float(np.sum([p["realized"] for p in trades])))

    res["hist"] = stats(past)
    res["hist_trig"] = stats([p for p in past if p["trigger"] == t["trigger"]])
    return res


def tm_verdict(res):
    mc = res["mc"]
    if mc is None:
        return "pas assez d'historique pour simuler"
    edge = mc["tp1"] - mc["sl"]
    if edge >= 0.15:
        return "plutôt favorable"
    if edge <= -0.10:
        return "défavorable : le SL sort plus souvent que le TP1"
    return "proche d'un pile ou face"


def format_tm(res, t, tf):
    side = "ACHAT" if t["dir"] == 1 else "VENTE"
    lines = ["⏳ *Time Machine*"]
    mc = res["mc"]
    if mc:
        lines += [
            f"{res['n_sims']:,} séances simulées sur {res['hours']:g} h (bougies {tf} des {mc['days']:.0f} derniers jours)".replace(",", " "),
            f"TP1 avant SL : *{mc['tp1'] * 100:.0f} %* · SL d'abord : *{mc['sl'] * 100:.0f} %* · rien en {res['hours']:g} h : {mc['none'] * 100:.0f} %",
            f"TP2 avant SL : {mc['tp2'] * 100:.0f} % · TP3 avant SL : {mc['tp3'] * 100:.0f} %",
        ]
    h = res["hist"]
    if h:
        lines.append(f"Historique : {h['n']} signaux {side} {tf} passés → TP1 atteint {h['tp1']} fois "
                     f"({h['tp1'] / h['n'] * 100:.0f} %), SL direct {h['sl']} · moyenne {h['avg']:+.2f}R")
    ht = res["hist_trig"]
    if ht and h and ht["n"] != h["n"]:
        lines.append(f"Même déclencheur ({trigger_txt(t['trigger'])}) : {ht['n']} signaux · TP1 {ht['tp1']} "
                     f"· moyenne {ht['avg']:+.2f}R")
    lines.append(f"Verdict : {tm_verdict(res)}. Simulation, pas une prédiction.")
    return "\n".join(lines)


# ───────────────────────────── Risk Manager (PASS / BLOCK) ─────────────────────────────
def hm(s):
    hh, mm = str(s).split(":")
    return int(hh) * 60 + int(mm)


def size_ok(t, cfg):
    if any(compte_on(cfg, c) for c in COMPTES):
        return True  # chaque compte calcule son lot et refuse lui-même un trade trop gros
    ps = position_size(t, cfg)
    return ps["lots"] >= ps["min_lot"] - 1e-9


def risk_check(t, tf, cfg, state, ts, skip_size=False):
    """Vérifie le trade contre tes limites. Retourne (PASS ?, lignes)."""
    checks = []
    ps = position_size(t, cfg)

    ok = ps["lots"] >= ps["min_lot"] - 1e-9
    checks.append((ok, f"Taille {ps['lots']:.2f} lot, perte au SL {ps['loss']:.2f} $ ≤ {ps['risk_usd']:.2f} $" if ok else
                   f"SL trop loin : même {ps['min_lot']:.2f} lot perdrait {ps['min_loss']:.2f} $ (max {ps['risk_usd']:.2f} $)"))

    p1 = cfg["tp1_percent"] / 100
    p2 = min(cfg["tp2_percent"], 100 - cfg["tp1_percent"]) / 100
    p3 = max(0.0, 1 - p1 - p2) if t.get("has_tp3", True) else 0.0
    avg_r = p1 * cfg["tp1_r"] + p2 * cfg["tp2_r"] + p3 * cfg["tp3_r"]
    need = cfg.get("min_reward_risk", 1.5)
    checks.append((avg_r >= need - 1e-9, f"Gain:risque moyen {avg_r:.2f} (min {need:g})"))

    min_stop = cfg.get("min_stop_usd", 1.0)
    checks.append((t["risk"] >= min_stop, f"Stop à {t['risk']:.2f} $ de l'entrée (min {min_stop:g} $, sinon le spread le sort)"))

    p = ts.tz_convert(PARIS)
    m = p.hour * 60 + p.minute
    w0, w1 = cfg.get("entry_window_paris", ["00:00", "24:00"])
    in_win = hm(w0) <= m < hm(w1)
    checks.append((in_win, f"Heure {p.strftime('%H:%M')} dans la fenêtre {w0}–{w1} (Paris)"))

    ny = ts.tz_convert(NY)
    last_fri = cfg.get("friday_last_entry_ny", "15:00")
    fri_ok = not (ny.day_of_week == 4 and ny.hour * 60 + ny.minute >= hm(last_fri))
    checks.append((fri_ok, "Pas trop près de la fermeture du vendredi" if fri_ok else
                   f"Vendredi après {last_fri} (New York) : fermeture du week-end trop proche"))

    today = ny_day(pd.DatetimeIndex([ts]))[0]
    sent_today = sum(1 for k, v in state.get("decisions", {}).items() if v in SENT_DECISIONS
                     and ny_day(pd.DatetimeIndex([pd.Timestamp(k.rsplit("|", 1)[-1])]))[0] == today)
    max_tr = cfg.get("max_trades_per_day", 20)
    checks.append((sent_today < max_tr, f"Trades envoyés aujourd'hui : {sent_today} (max {max_tr})"))

    if skip_size:
        checks = checks[1:]
    passed = all(ok for ok, _ in checks)
    head = f"🛡️ *Contrôle du risque : {'PASS' if passed else 'BLOCK'}* ({sum(ok for ok, _ in checks)}/{len(checks)})"
    if not passed:
        return passed, " · ".join(txt for ok, txt in checks if not ok)
    return passed, "\n".join([head] + ["✅ " + checks[0][1]])


# ───────────────────────────── graphique ─────────────────────────────
def chart_png(df, x, t, tf, cfg):
    try:
        import io

        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:  # noqa: BLE001
        print(f"Graphique impossible ({e})")
        return None
    d = df.iloc[-120:]
    xx = x.iloc[-120:]
    n = len(d)
    fig, ax = plt.subplots(figsize=(11, 6), dpi=110)
    fig.patch.set_facecolor("#131722")
    ax.set_facecolor("#131722")
    for i, (_, r) in enumerate(d.iterrows()):
        col = "#26a69a" if r.Close >= r.Open else "#ef5350"
        ax.vlines(i, r.Low, r.High, color=col, linewidth=0.8)
        ax.add_patch(plt.Rectangle((i - 0.35, min(r.Open, r.Close)), 0.7, max(abs(r.Close - r.Open), 1e-6), color=col))
    ax.plot(range(n), xx["emaF"].values, color="orange", lw=1, label=f"EMA{cfg['ema_fast']}")
    ax.plot(range(n), xx["emaM"].values, color="#00bcd4", lw=1.3, label=f"EMA{cfg['ema_mid']}")
    ax.plot(range(n), xx["emaS"].values, color="#ab47bc", lw=1.3, label=f"EMA{cfg['ema_slow']}")
    levels = [("Entrée", t["entry"], "#2962ff"), ("SL", t["sl0"], "#ff1744"), ("TP1", t["tp1"], "#66bb6a"),
              ("TP2", t["tp2"], "#43a047"), ("TP3", t["tp3"], "#00c853")]
    for name, y, c in levels:
        ax.axhline(y, color=c, lw=1.2, ls="--" if name.startswith("TP") and name != "TP3" else "-")
        ax.text(n + 0.5, y, f" {name} {px(y)}", color="white", fontsize=8, va="center",
                bbox=dict(facecolor=c, edgecolor="none", pad=1.5))
    ys = [d["Low"].min(), d["High"].max()] + [y for _, y, _ in levels]
    lo_y, hi_y = min(ys), max(ys)
    pad = (hi_y - lo_y) * 0.06
    ax.set_ylim(lo_y - pad, hi_y + pad)
    days = ny_day(df.index)
    prev = [dd for dd in set(days) if dd < days[-1]]
    if prev:
        pdf = df[np.asarray(days == max(prev), dtype=bool)]
        for name, y in (("Haut veille", pdf["High"].max()), ("Bas veille", pdf["Low"].min())):
            if lo_y - pad <= y <= hi_y + pad:  # seulement s'il est dans le cadre
                ax.axhline(y, color="#9e9e9e", lw=0.8, ls=":")
                ax.text(n * 0.35, y, name, color="#bdbdbd", fontsize=7, va="bottom")
    ax.axvline(n - 1, color="#ffeb3b", lw=0.6, alpha=0.5)
    step = max(1, n // 8)
    ax.set_xticks(range(0, n, step))
    ax.set_xticklabels([i.tz_convert(PARIS).strftime("%d/%m %H:%M") for i in d.index[::step]], fontsize=7, color="#b2b5be")
    ax.tick_params(axis="y", colors="#b2b5be", labelsize=8)
    for s in ax.spines.values():
        s.set_color("#363a45")
    ax.grid(color="#2a2e39", lw=0.5)
    ax.set_xlim(-1, n + 12)
    side = "ACHAT" if t["dir"] == 1 else "VENTE"
    ax.set_title(f"{cfg.get('symbol_name', 'XAUUSD')} {tf} — signal {side} (score {t['score']}/5)", color="white", fontsize=11)
    ax.legend(loc="upper left", fontsize=7, facecolor="#1e222d", labelcolor="white", edgecolor="#363a45")
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    return buf.getvalue()


# ───────────────────────────── analyse par Claude ─────────────────────────────
# Résultats mesurés sur XAUUSD du 21/12/2021 au 21/12/2026 avec les signaux de ce bot (8 038 trades, hors nuit, frais et swap compris,
# gestion TP1-TP4). Valeurs : (nombre de trades, % qui touchent TP1, résultat moyen en R par position).
STATS_TRADES = {'confluence|30m|0-2/5': (983, 49, -0.08),
                'confluence|30m|3/5': (576, 47, -0.12),
                'confluence|30m|4/5': (706, 51, -0.01),
                'confluence|30m|5/5': (498, 57, 0.20),
                'tendance|1h|0-2/5': (570, 48, -0.11),
                'tendance|1h|3/5': (180, 49, -0.09),
                'tendance|1h|4/5': (190, 59, 0.18),
                'tendance|1h|5/5': (384, 58, 0.18)}
STATS_HEURES = {'8-9h': (1705, 50, -0.08), '10-12h': (1463, 52, -0.03), '13-14h': (1387, 49, -0.07), '15-17h': (2179, 52, -0.01), '18-20h': (924, 49, -0.1), '21-23h': (380, 51, -0.09)}
STATS_HEURES_55 = {'8-9h': (198, 52, -0.05), '10-12h': (182, 55, 0.15), '13-14h': (191, 50, 0.05), '15-17h': (429, 58, 0.17), '18-20h': (229, 62, 0.19), '21-23h': (106, 57, 0.01)}


def heure_tranche(h):
    return next((k for a, b, k in ((8, 9, "8-9h"), (10, 12, "10-12h"), (13, 14, "13-14h"), (15, 17, "15-17h"), (18, 20, "18-20h"),
                                   (21, 23, "21-23h")) if a <= h <= b), None)


def cas_semblables(t, tf, ts):
    """Ce que les trades du même type ont vraiment donné : le point de départ de la note de Claude."""
    nv = sum(bool(v) for v in (t.get("votes") or []))
    grp = f"{nv}/5" if nv >= 3 else "0-2/5"
    fr = lambda s_: f"{s_[0]} trades, TP1 touché {s_[1]} % du temps, résultat moyen {s_[2]:+.2f}R"
    out = []
    a = STATS_TRADES.get(f"{method_of(t)}|{tf}|{grp}")
    if a:
        out.append(f"- Même méthode, même unité de temps, vote {grp} : {fr(a)}" + (" (échantillon trop petit pour conclure)" if a[0] < 60 else ""))
    k = heure_tranche(ts.tz_convert(PARIS).hour)
    if k:
        out.append(f"- Même tranche horaire ({k}), tous votes : {fr(STATS_HEURES[k])}")
        if nv == 5:
            out.append(f"- Même tranche horaire, votes 5/5 seulement : {fr(STATS_HEURES_55[k])}")
    pct = t["risk"] / t["entry"] * 100
    if pct < 0.15:
        out.append(f"- SL très serré ({pct:.2f} % du prix) : ces trades ont donné en moyenne -0,19R, les frais y pèsent trop lourd.")
    return ("\nCAS SEMBLABLES (mesurés sur 5 ans) :\n" + "\n".join(out)) if out else ""


def bilan_notes(state):
    """Résultat réel des trades selon la note donnée : Claude voit s'il est trop généreux."""
    notes, by = state.get("notes", {}), {}
    for j in state.get("journal", []):
        n = notes.get(j.get("tid"))
        if n:
            by.setdefault(int(n), []).append(j["r"])
    if sum(map(len, by.values())) < 10:
        return ""
    return ("\nTES NOTES PASSÉES (résultat réel, petit échantillon) : "
            + " · ".join(f"{n}/10 : {len(v)} trades, {np.mean(v):+.2f}R" for n, v in sorted(by.items())))


SYSTEM_PROMPT = """Tu es un trader professionnel spécialisé dans l'or (XAUUSD) en intraday et un gestionnaire de risque exigeant.
Un système automatique (indicateur « Confluence Pro ») propose un trade. Ton rôle : noter ce trade pour décider s'il mérite d'être pris, en t'appuyant sur les principes des grands classiques du trading :
- Tendance et unités de temps multiples (Elder, Triple Screen ; Murphy) : un signal contre la tendance supérieure est plus faible.
- Contexte et action des prix (Al Brooks) : tendance claire ou range ? qualité de la bougie signal ? marché trop étendu loin de sa moyenne ?
- Supports et résistances : un achat juste sous une résistance (plus haut d'hier, sommet récent, chiffre rond, haut du range Asie) ou une vente juste au-dessus d'un support laisse peu de place ; il faut idéalement au moins 1R de champ libre jusqu'au premier obstacle.
- Liquidité : les plus hauts/plus bas évidents attirent souvent des mèches (chasse aux stops) ; un stop placé juste derrière un niveau évident est fragile.
- Volatilité et sessions : l'or bouge surtout à Londres et New York ; la session Asie et la fin de New York donnent plus de faux signaux.
- Annonces économiques : éviter d'entrer dans les 30 minutes avant une annonce USD à fort impact (CPI, NFP, FOMC, PCE…). Juste après, un « news trade » est possible, seulement dans le sens du chiffre et de la réaction du prix.
- Gestion du risque (Van Tharp, Mark Douglas) : penser en R et en probabilités, être sélectif, ne garder que les configurations au-dessus de la moyenne.

COMPLÉMENT — grille des grands livres de trading. Elle s'AJOUTE aux règles ci-dessus, aux mesures plus bas et à la logique propre de chaque méthode ; elle ne les remplace jamais. Sers-t'en pour affiner la note (confirmations en plus, défauts en plus), pas pour rejeter une méthode parce qu'elle raisonne autrement (un order block ou un sweep ICT n'a pas besoin d'une figure de Nison pour être valide) :
- Livermore (Mémoires d'un spéculateur) : trader dans la ligne de moindre résistance (structure de sommets et creux indiquée dans le contexte) ; entrer près d'un point pivot qui vient de céder, pas au milieu de nulle part ; ne pas forcer un trade dans un marché qui hésite.
- Nison (bougies japonaises) : une figure n'a de valeur qu'à un niveau important et dans le contexte ; une figure qui confirme est un plus, une figure qui CONTREDIT le trade (indiquée dans le contexte) est un défaut.
- Aziz (Comment vivre du day trading) : setups nets ; pour un 9 ou un 10, idéalement 2R de champ libre jusqu'au premier obstacle.
- Schwager (Les magiciens des marchés) : le stop doit être à un endroit logique, là où l'idée est invalidée.
- Douglas (Traders : entrez dans la zone) et Hougaard (Best Loser Wins) : chaque trade n'est qu'un parmi une série, un bon setup peut perdre ; si le contexte signale plusieurs pertes d'affilée, sois plus exigeant (risque de trade de revanche).

Études de référence (à utiliser comme repères, pas comme certitudes) :
- Moskowitz, Ooi & Pedersen, « Time Series Momentum » (2012) ; Hurst, Ooi & Pedersen, « A Century of Evidence on Trend-Following » (2017) : sur les contrats à terme, matières premières comprises, la tendance des derniers mois tend à continuer.
- Osler, Réserve fédérale de New York (2001, 2002, marché des changes) : les ordres stop se regroupent autour des chiffres ronds ; les tendances se retournent souvent sur ces niveaux, et accélèrent une fois qu'ils sont franchis.
- Gao, Han, Li & Zhou (2018) et travaux sur les ETF or et argent : l'élan intraday est plus fort les jours volatils.
- Barber, Lee, Liu & Odean : la majorité des day traders perdent de l'argent après frais ; la sélectivité est essentielle.

Mesures faites sur XAUUSD de 2021 à 2026 avec les règles de ce bot (0,40 $ de frais, SL = 1R, TP 1R/2R/3R) :
- Cinq stratégies de fond votent sur chaque trade (tendance D1, momentum 60 jours, tendance H4, tendance H1, régime). Résultat moyen par trade selon leur accord : 2/5 ou moins -0,09R ; 3/5 -0,11R ; 4/5 +0,03R ; 5/5 +0,19R. L'accord complet est la seule zone gagnante : sois nettement plus exigeant quand il manque des voix, surtout D1 ou H4.
- La méthode Tendance H1 avec 5/5 gagne environ +0,19R par trade, et perd un peu à 3/5 (-0,05R).

Ce que montrent les recherches et tests récents sur l'or (à connaître avant de noter) :
- Suivi de tendance et cassures : les familles qui tiennent le mieux d'une période à l'autre. Les achats « parce que ça a baissé » et les rebonds de RSI ou de Bollinger, réglés sur le passé, échouent le plus souvent ensuite. Un trade contre la tendance doit donc avoir un motif bien plus fort.
- Concepts ICT/SMC (order block, FVG, CHoCH, prise de liquidité) : testés mécaniquement et seuls, ils ne battent pas des entrées au hasard. Ils servent à placer l'entrée et le SL, pas à créer un avantage : c'est l'accord avec la tendance D1/H4/H1 qui compte.
- Frais : plus le SL est serré, plus le spread mange le gain. Un SL sous 0,15 % du prix est un défaut.
- Horaires, votes 5/5, 5 ans : 15h-20h (Paris) est le meilleur moment (+0,17 à +0,19R) ; 8h-9h est en moyenne légèrement perdant.
- Séries : même un bon système (56 % de TP1 touchés à 5/5) enchaîne plusieurs pertes. Une perte récente ne rend pas le prochain trade meilleur.
- Prudence : ces moyennes profitent d'un or très directionnel en 2025-2026 ; en 2022-2024, même les 5/5 étaient proches de zéro.

MÉTHODE OBLIGATOIRE avant de noter. Fais ces étapes dans le champ « analyse », dans l'ordre, puis seulement donne la note :
1. Base : lis « CAS SEMBLABLES ». Si leur résultat moyen est négatif, pars de 5 ; s'il est positif, pars de 6 ; s'il est absent ou trop petit, pars de 5.
2. Tendance : D1, momentum, H4 et H1 vont-ils dans le sens du trade ? Lequel s'oppose ?
3. Place : à combien de R est le premier obstacle réel (niveau d'hier, Asie, sommet ou creux, chiffre rond de 50 ou 100 $) ? Moins de 1R est un défaut sérieux.
4. Déclencheur et SL : la bougie signal confirme-t-elle ? Le SL est-il derrière un niveau logique, ou juste derrière une liquidité évidente ?
5. Moment : heure, annonces, volatilité, marché déjà trop étendu ?
6. L'avocat du diable : quelle est la meilleure raison de NE PAS prendre ce trade ? Si elle est solide, baisse la note.
Ajoute ou retire des points selon ces étapes. Plafond : si les cas semblables sont négatifs en moyenne, la note maximale est 8. Utilise seulement les données fournies ; si une donnée manque, dis-le au lieu de la supposer. Si « TES NOTES PASSÉES » montre que tes bonnes notes perdent, sois plus sévère, sans conclure trop vite sur peu de trades.

Le nombre de stratégies d'accord est indiqué dans le contexte. Un trade qui n'a pas la majorité (moins de 3/5) ne sera envoyé que si tu lui donnes au moins 8/10 : réserve cette note à une configuration vraiment nette.

Le signal vient d'une de ces deux méthodes (indiquée dans le message) ; juge-le selon SA logique :
- Tendance H1 : suivi de tendance ; vérifie que le prix n'est pas déjà trop étendu, que la cassure ou le repli est net et qu'il reste de la place jusqu'au prochain niveau majeur.
- Confluence Pro : indicateurs de tendance et de momentum, déclenchés par un pullback, une cassure ou la cassure du range d'ouverture.
Tu reçois (parfois) le graphique, l'analyse du soir (le plan préparé la veille : un trade qui le contredit doit avoir une très bonne raison), les niveaux clés avec leur distance en R, les indicateurs, les annonces, les titres de presse récents sur l'or, le résultat de la « Time Machine » (simulation Monte Carlo des prochaines heures et historique des signaux passés) et les 40 dernières bougies.
Les titres de presse sont des pistes, pas des faits : ne t'appuie pas sur un titre seul. La Time Machine est une simulation, pas une prédiction : utilise-la comme un contrôle de réalité (si le SL sort plus souvent que le TP1, sois plus exigeant).
Donne une NOTE de 1 à 10 à la QUALITÉ DU TRADE proposé (pas à ta certitude) : un mauvais trade dont tu es sûr qu'il est mauvais a une note basse.
- 10 : configuration exceptionnelle, tout est aligné (tendance, niveau, déclencheur, volume, session), champ libre d'au moins 2R, aucune objection.
- 9 : très bon trade, à prendre ; au plus une réserve mineure.
- 8 : presque valide ; bon trade, mais il manque une confirmation nette.
- 7 : risqué ; idée défendable, mais un vrai défaut (obstacle proche, contre-tendance, range, volume absent…).
- 5-6 : médiocre. 1-4 : mauvais.
Les notes 9 et 10 sont marquées « à prendre » et engagent de l'argent réel : elles doivent rester rares et se mériter. Ne gonfle jamais une note ; dans le doute, mets la plus basse. Ne modifie pas l'entrée, le SL ni les TP.
Réponds UNIQUEMENT avec un objet JSON valide, en français, sans texte autour :
{"analyse": "les 6 étapes, une phrase courte chacune (120 mots max au total)", "note": entier de 1 à 10, "resume": "une phrase courte (20 mots max)", "raisons": ["raison 1", "raison 2", "raison 3"], "vigilance": "le principal point à surveiller, en quelques mots", "lecon": "le principe des livres qui compte le plus pour ce trade, avec l'auteur (15 mots max)", "news_trade": true si une actualité en cours est le moteur principal du mouvement et va dans le sens du trade, sinon false}"""


def ask_claude(png, context, t, tf, cfg):
    side = "ACHAT (long)" if t["dir"] == 1 else "VENTE (short)"
    m = method_of(t)
    trade_txt = (
        f"Trade proposé : {side} XAUUSD {tf}\n"
        f"Méthode : {METHOD_LABEL[m]} — {METHOD_HELP[m]}\n"
        f"Déclencheur : {t['trigger']} · score {t['score']}/5 "
        f"({', '.join(f'{lab} : ' + ('oui' if c else 'non') for lab, c in zip(CHECK_LABELS[m], t['checks']))})\n"
        + (f"Détail : {t['detail']}\n" if t.get("detail") else "")
        + 
f"Entrée {px(t['entry'])} · SL {px(t['sl0'])} (risque {t['risk']:.2f} $ = 1R) · "
        f"TP1 {px(t['tp1'])} (1R) · TP2 {px(t['tp2'])} (2R) · TP3 {px(t['tp3'])} (3R)\n\n"
        f"Contexte de marché :\n{context}"
    )
    content = []
    if png and cfg.get("ai_send_chart", False):  # image coûteuse en tokens ; les bougies et niveaux sont déjà en texte
        import base64

        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                     "data": base64.b64encode(png).decode()}})
    content.append({"type": "text", "text": trade_txt})
    verdict, err = call_claude(cfg, SYSTEM_PROMPT, content, max(1500, int(cfg.get("ai_max_tokens", 600))), need="note")
    if verdict is None:
        print(f"Note de Claude : échec ({err})")
        return None, err
    note = int(round(float(verdict["note"])))
    if not 1 <= note <= 10:
        return None, f"API Claude : note invalide ({verdict['note']})"
    verdict["note"] = note
    print(f"Note de Claude : {note}/10 · {verdict.get('analyse', 'analyse absente')}")
    verdict["decision"] = tier_of(note, cfg)  # la décision vient toujours de la note
    return verdict, None


def call_claude(cfg, system, content, max_tokens, need):
    """Appelle l'API Claude et retourne (objet JSON, erreur). `need` : champ obligatoire dans la réponse."""
    key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
    if not key:
        return None, "clé ANTHROPIC_API_KEY absente"
    # prompt système mis en cache : relu à ~5 % du prix tant qu'il revient dans les 5 minutes
    sys_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    body = json.dumps({"model": cfg.get("ai_model", "claude-sonnet-5-5"), "max_tokens": max_tokens, "system": sys_blocks,
                       "messages": [{"role": "user", "content": content}]}).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
    )
    last_err = None
    for _ in range(2):  # 1 nouvel essai si la réponse est vide, coupée ou incomplète
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                resp = json.loads(r.read().decode(errors="ignore"))
            text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
            i, j = text.find("{"), text.rfind("}")
            if i == -1 or j <= i:
                last_err = f"API Claude : pas de JSON (stop={resp.get('stop_reason')}) : {text[:200] or 'texte vide'}"
                continue
            out = json.loads(text[i: j + 1], strict=False)  # accepte un retour à la ligne dans l'analyse
            if not out.get(need):
                last_err = f"API Claude : champ « {need} » absent"
                continue
            return out, None
        except urllib.error.HTTPError as e:
            last_err = f"API Claude : erreur {e.code} {e.read().decode(errors='ignore')[:300]}"
            if e.code not in (429, 500, 502, 503, 529):
                break
            time.sleep(3)
        except Exception as e:  # noqa: BLE001
            last_err = f"API Claude : {type(e).__name__} : {e}"
    return None, last_err


def format_verdict(v):
    return (f"🧠 Claude : {TIER_LABEL[v['decision']]} · {v['note']}/10\n"
            f"{v.get('resume', '')}")


def send_photo(png, caption=""):
    token = (os.getenv("TELEGRAM_TOKEN") or "").strip()
    chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not (token and chat and png):
        if png:
            path = os.path.join(HERE, "dernier_signal.png")
            open(path, "wb").write(png)
            print(f"(mode test : graphique enregistré dans {path})")
        return
    boundary = "----confluencebot" + str(int(time.time() * 1000))
    parts = []
    for k, v in (("chat_id", chat), ("caption", caption[:1000])):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"signal.png\"\r\n"
                 "Content-Type: image/png\r\n\r\n".encode() + png + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto", data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            print("Telegram : graphique envoyé" if r.status == 200 else f"Telegram : graphique, statut {r.status}")
    except Exception as e:  # noqa: BLE001
        print(f"Telegram : graphique non envoyé ({e})")


def review_signal(df, x, t, tf, cfg, source, state, events=()):
    """Décide si un signal est envoyé. Retourne la décision."""
    last = df.index[-1]
    kb = pris_keyboard(tid_of(tf, method_of(t), t["opened"]))  # boutons No trade / 1 position / 3 positions

    # stop journalier : seulement sur les trades réellement envoyés
    if cfg.get("daily_stop", True):
        day = ny_day(pd.DatetimeIndex([last]))[0]
        day_r = sum(j["r"] for j in state["journal"] if j.get("ok", True) and j["tf"] == tf
                    and j.get("method", "confluence") == method_of(t)
                    and ny_day(pd.DatetimeIndex([pd.Timestamp(j["t"])]))[0] == day)
        if day_r <= -cfg.get("daily_stop_r", 3.0):
            print(f"{tf} : signal ignoré, stop journalier atteint ({day_r:+.2f}R)")
            return "STOP"

    # heures calmes : le trade est analysé et suivi en silence, jamais envoyé
    if is_night(cfg):
        print(f"{tf} {METHOD_LABEL[method_of(t)]} : signal de nuit, suivi en silence")
        return "NUIT"

    # vote : la majorité suffit ; sinon le signal ne part que si Claude le juge très bon
    v = t.get("votes") or [False] * 5
    solo = method_of(t) != "news" and cfg.get("vote_required", True) and not vote_passes(v, cfg)
    show = cfg.get("send_rejected", False) and not solo  # un signal refusé n'est montré que s'il avait la majorité

    # annonces : bloqué juste avant ; juste après, seulement dans le sens de la news, et signalé « news trade »
    news, _ = news_around(last)
    _, block = news_around(pd.Timestamp.now(tz="UTC"))
    if cfg.get("news_filter", True) and method_of(t) != "news":
        wait = cfg.get("news_block_minutes", 30)
        why = ""
        if block and 0 <= block[1] <= wait:
            why = f"annonce USD à fort impact « {block[0]} » dans {block[1]:.0f} min"
        elif NEWS_NOW and NEWS_NOW["dir"] == t["dir"]:
            t["news"] = NEWS_NOW["text"]
        elif NEWS_NOW and NEWS_NOW["dir"] == -t["dir"]:
            why = "contre le sens de la news : " + NEWS_NOW["text"]
        elif block and -wait <= block[1] < 0:
            why = f"annonce « {block[0]} » toute récente, sens pas clair"
        if why:
            print(f"{tf} : signal bloqué, {why}")
            if show:
                send(format_signal(t, tf, cfg, status=f"🚫 *NON VALIDÉ* · {why}"), buttons=kb)
            return "NEWS" if show else "VOTE"

    # Risk Manager : un trade qui dépasse tes limites n'est jamais envoyé
    passed, risk_txt = risk_check(t, tf, cfg, state, last, skip_size=True)
    if not passed:
        print(f"{tf} : signal bloqué par le contrôle du risque\n{risk_txt.replace('*', '')}")
        if show:
            send(format_signal(t, tf, cfg, status=f"🚫 *NON VALIDÉ* · contrôle du risque : {risk_txt}"), buttons=kb)
        return "RISQUE" if show else "VOTE"

    # Time Machine : rejoue le trade avant de le prendre
    tm_txt = ""
    if cfg.get("time_machine", True):
        try:
            tm = time_machine(df, t, tf, cfg, events)
            tm_txt = format_tm(tm, t, tf)
            mc = tm["mc"]
            min_tp1 = cfg.get("tm_min_tp1_percent", 0)
            if mc and min_tp1 and mc["tp1"] * 100 < min_tp1:
                print(f"{tf} : signal écarté par la Time Machine (TP1 avant SL {mc['tp1'] * 100:.0f} % < {min_tp1} %)")
                if show:
                    send(format_signal(t, tf, cfg, status=f"🚫 *NON VALIDÉ* · Time Machine : TP1 avant SL "
                                                          f"{mc['tp1'] * 100:.0f} % seulement"), buttons=kb)
                return "TM" if show else "VOTE"
        except Exception as e:  # noqa: BLE001
            print(f"{tf} : Time Machine impossible ({e})")
    base_msg = format_signal(t, tf, cfg)

    png = chart_png(df, x, t, tf, cfg)
    if not cfg.get("ai_review", True):
        send_photo(png, f"Signal {sig_name(t, tf)}")
        send(base_msg, buttons=kb)
        return "SANS_IA"

    streak = losing_streak(state)
    verdict, err = ask_claude(png, market_context(df, x, t, tf, news, tm_txt, plan_for_prompt(state), streak)
                              + cas_semblables(t, tf, last) + bilan_notes(state), t, tf, cfg)
    if verdict is None:
        print(f"{tf} : {err}")
        if solo:
            return "VOTE"  # sans la note de Claude, une stratégie seule ne suffit pas
        if cfg.get("if_ai_fails", "send") == "send" and size_ok(t, cfg):
            send_photo(png, f"Signal {sig_name(t, tf)}")
            send(format_signal(t, tf, cfg, note="⚠️ Analyse Claude indisponible : vérifie le graphique toi-même."), buttons=kb)
            return "SANS_IA"
        return "ERREUR_IA"

    dec, note = verdict["decision"], verdict["note"]
    tilt = cfg.get("tilt_losses", 2)
    if tilt and streak >= tilt and dec == "PRENDRE" and note < cfg.get("ai_take_min", 9) + cfg.get("tilt_extra_note", 1):
        dec = "PRESQUE"  # Douglas / Hougaard : après une série de pertes, seuls les meilleurs setups passent
        verdict["vigilance"] = (f"{streak} pertes d'affilée : il faut {cfg.get('ai_take_min', 9) + cfg.get('tilt_extra_note', 1)}/10 "
                                "pour « à prendre ». Pas de trade de revanche.")
    if solo and note < cfg.get("vote_solo_note", 8):
        print(f"{tf} {METHOD_LABEL[method_of(t)]} : {sum(v)}/5 stratégies et note {note}/10, pas assez bon pour partir seul")
        return "VOTE"
    if verdict.get("news_trade") is True and not t.get("news"):
        t["news"] = "Actualité en cours sur l'or, dans le sens du trade (d'après les titres de presse)"
    ps = position_size(t, cfg)
    if dec != "EVITER" and not size_ok(t, cfg):
        dec = "TAILLE"
    state.setdefault("notes", {})[tid_of(tf, method_of(t), t["opened"])] = note
    print(f"{tf} : Claude → {dec} {note}/10 · {verdict.get('resume', '')}")
    cinq = sum(map(bool, v)) == 5 and dec != "TAILLE"
    if cinq:
        dec = "PRENDRE"  # accord complet : pris automatiquement sur tous les comptes actifs, la note de Claude reste une information
    if dec == "PRENDRE":
        send_photo(png, f"{sig_name(t, tf)} · note {note}/10")
    if dec != "EVITER" or cfg.get("send_rejected", False):
        extra = "" if size_ok(t, cfg) else (f"⚠️ Même {ps['min_lot']:.2f} lot perdrait {ps['min_loss']:.0f} $ au SL : "
                                            f"au-dessus de ta limite de {ps['risk_usd']:.0f} $ par trade.")
        same = sum(1 for k in state.get("suivis", {}).values() if k["dec"] in ACTION_DECISIONS and k["trade"]["dir"] == t["dir"])
        if same:
            extra += ("\n" if extra else "") + (f"ℹ️ Déjà {same} trade{'s' if same > 1 else ''} ouvert{'s' if same > 1 else ''} dans le même "
                                               "sens : si le marché se retourne, ils perdent ensemble.")
        head = f"{'✅ *À PRENDRE · accord 5/5*' if cinq else TIER_LABEL[dec]} · Claude {note}/10"
        if t.get("news"):
            head = "⚡ *NEWS TRADE* · " + head
        if solo:
            head += f"\n☝️ Signal isolé : seulement {sum(v)}/5 stratégies d'accord, envoyé pour la qualité de l'analyse"
        send(format_signal(t, tf, cfg, verdict, note=extra, status=head), buttons=kb)
    return dec


# ───────────────────────────── bilan de la semaine ─────────────────────────────
def week_id(ts):
    t = ts.tz_convert(NY) + pd.Timedelta(hours=6)  # la séance du dimanche soir compte pour la semaine suivante
    y, w, _ = t.isocalendar()
    return f"{y}-S{w:02d}"


def weekly_report(state, cfg, week):
    allw = [j for j in state.get("journal", []) if j["week"] == week]
    trades = [j for j in allw if j.get("ok", True)]
    rejected = [j for j in allw if not j.get("ok", True)]
    risk_usd = cfg["account_size"] * cfg["risk_percent"] / 100
    lines = [f"📊 *Bilan de la semaine {week}* — {cfg.get('symbol_name', 'XAUUSD')}"]
    if not trades:
        lines.append("Aucun trade envoyé et clôturé cette semaine.")
    else:
        best = None
        groups = sorted({(j["tf"], j.get("method", "confluence")) for j in trades})
        for tf, meth in groups:
            tt = [j for j in trades if j["tf"] == tf and j.get("method", "confluence") == meth]
            tf = f"{tf} · {METHOD_LABEL.get(meth, meth)}"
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
            lines.append(f"Meilleure combinaison : {best[0]} ({best[1]:+.2f}R)")
    if rejected:
        rr = sum(j["r"] for j in rejected)
        verdict = "✅ les filtres ont eu raison de les écarter" if rr < 0 else "⚠️ ces trades auraient rapporté : à surveiller"
        why = {}
        for j in rejected:
            why[j.get("dec", "?")] = why.get(j.get("dec", "?"), 0) + 1
        names = {"PRESQUE": "presque valides 8/10", "RISQUE_IA": "risqués 7/10", "EVITER": "non validés par Claude", "NEWS": "annonces", "RISQUE": "contrôle du risque", "TM": "Time Machine",
                 "VOTE": "accord trop faible, non envoyés", "NUIT": "nuit 0h-8h, non envoyés", "TAILLE": "trop gros pour le compte"}
        detail = ", ".join(f"{names.get(k, k)} {v} ({sum(j['r'] for j in rejected if j.get('dec') == k):+.2f}R)"
                           for k, v in why.items())
        for nm, f in [(f"Accord {n}/5", lambda j, n=n: j.get("nv") == n) for n in (5, 4, 3)] + [
                ("Signaux isolés (2/5 ou moins)", lambda j: j.get("nv") is not None and j["nv"] <= 2), ("⚡ News trades", lambda j: j.get("news"))]:
            g = [j["r"] for j in allw if f(j)]
            if g:
                lines.append(f"🗳️ {nm} : {len(g)} trades, {sum(g):+.2f}R (moyenne {sum(g) / len(g):+.2f}R)")
        lines.append(f"\n🚫 Signaux écartés ({detail}) : {len(rejected)} → auraient fait *{rr:+.2f}R*\n{verdict}")
    return "\n".join(lines)


def my_r_report(state, cfg, week, head=True):
    """Tes R réels : seulement les trades où tu as répondu 1 position ou 3 positions (No trade = 0R, compté à part)."""
    pris = state.get("pris", {})
    js = [j for j in state.get("journal", []) + state.get("journal_meca", []) if j["week"] == week and j.get("tid") in pris]
    risk_usd = cfg["account_size"] * cfg["risk_percent"] / 100
    lines = [f"👤 *Tes R — semaine {week}*" if head else "\n━━━━━━━━━━\n👤 *Tes trades réellement pris*"]
    taken = [(j, pris[j["tid"]]) for j in js if pris[j["tid"]] in (1, 3)]
    skipped = [j for j in js if pris[j["tid"]] == 0]
    if not taken:
        lines.append("Aucun trade pris (1 ou 3 positions) et terminé cette semaine.")
    else:
        rs = [j.get(f"r{n}", 0.0) for j, n in taken]
        g, p = sum(r for r in rs if r > 1e-4), sum(r for r in rs if r < -1e-4)
        win = sum(1 for r in rs if r > 1e-4)
        for n in (1, 3):
            rn = [j.get(f"r{n}", 0.0) for j, k in taken if k == n]
            if rn:
                lines.append(f"{PRIS_LABEL[n]} : {len(rn)} trade{'s' if len(rn) > 1 else ''} · net *{sum(rn):+.2f}R*")
        lines += [f"Total : {len(taken)} trade{'s' if len(taken) > 1 else ''} · réussite {win / len(taken) * 100:.0f} %",
                  f"R gagnés : *{g:+.2f}R* · R perdus : *{p:.2f}R*",
                  f"Net : *{g + p:+.2f}R*  ≈ {(g + p) * risk_usd:+.2f} $ (à {risk_usd:.0f} $ par R)"]
    if skipped:
        miss = sum(j.get("r1", 0.0) for j in skipped)
        lines.append(f"❌ No trade : {len(skipped)} · avec 1 position ils auraient fait {miss:+.2f}R")
    sent = {j["tid"] for j in state.get("journal", []) if j["week"] == week and j.get("tid") and followed(j.get("dec"), cfg)}
    nr = len(sent - set(pris))
    if nr:
        lines.append(f"❔ {nr} trade{'s' if nr > 1 else ''} terminé{'s' if nr > 1 else ''} sans réponse aux boutons")
    return "\n".join(lines)


def maybe_weekly_report(state, cfg, force=False):
    now = pd.Timestamp.now(tz="UTC")
    ny = now.tz_convert(NY)
    after_close = (ny.day_of_week == 4 and ny.hour >= 17) or ny.day_of_week == 5 or (ny.day_of_week == 6 and ny.hour < 18)
    week = week_id(now)
    if force or (cfg.get("weekly_report", True) and after_close and state.get("last_report") != week):
        send(weekly_report(state, cfg, week) + "\n" + my_r_report(state, cfg, week, head=False) + res_bilan(cfg))
        if not force:
            state["last_report"] = week


# ───────────────────────────── boucle principale ─────────────────────────────
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            s = json.load(open(STATE_FILE))
            if isinstance(s, dict) and "last" in s:
                s.setdefault("journal", [])
                s.setdefault("decisions", {})
                return s
        except Exception:  # noqa: BLE001
            pass
    return {"last": {}, "journal": [], "last_report": None, "decisions": {}}


def save_state(state):
    cutoff = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=90)).isoformat()
    state["journal"] = [j for j in state["journal"] if j["t"] >= cutoff]
    keep = sorted(state["decisions"])[-500:]
    state["decisions"] = {k: state["decisions"][k] for k in keep}
    state["notes"] = {k: v for k, v in state.get("notes", {}).items() if k in state["decisions"]}
    state["calage_trades"] = {k: v for k, v in state.get("calage_trades", {}).items() if k in state["decisions"]}
    state["pris"] = {k: v for k, v in state.get("pris", {}).items() if k.split("|")[-1] >= cutoff}
    state["journal_meca"] = [j for j in state.get("journal_meca", []) if j["t"] >= cutoff]
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1)


SENT_DECISIONS = ("PRENDRE", "SANS_IA")
SILENT_DECISIONS = ("VOTE", "NUIT")  # jamais envoyés : suivis en silence pour mesurer si le bot a raison de les écarter
FILTERED_DECISIONS = ("PRESQUE", "RISQUE_IA", "EVITER", "NEWS", "RISQUE", "TM", "TAILLE") + SILENT_DECISIONS
ACTION_DECISIONS = SENT_DECISIONS + ("PRESQUE", "RISQUE_IA", "TAILLE")  # trades que tu peux avoir pris


def followed(dec, cfg):
    """Vrai si le trade a été reçu sur Telegram : on envoie alors aussi ses TP et son SL."""
    if dec in SILENT_DECISIONS:
        return False
    return dec in ACTION_DECISIONS or (dec in FILTERED_DECISIONS and cfg.get("send_rejected", False))


def followup(ev, tid, dec, tf, cfg, source, state):
    """Message TP/SL avec le niveau du trade ; pour un trade non validé, c'est un suivi « pour info »."""
    if dec not in ACTION_DECISIONS:
        ev = dict(ev, new_stop=None)  # pas de consigne de SL sur un trade qu'on déconseille
    msg = format_event(ev, tf, cfg, source)
    if dec in ("PRENDRE", "SANS_IA"):
        return msg
    note = state.get("notes", {}).get(tid)
    head = TIER_LABEL.get(dec, TIER_LABEL["EVITER"]) + (f" · Claude {note}/10" if note else "") + (" · ⚡ news" if ev["trade"].get("news") else "")
    if dec in ("NEWS", "RISQUE", "TM"):
        head += {"NEWS": " · annonce", "RISQUE": " · contrôle du risque", "TM": " · Time Machine"}[dec]
    msg = f"{head} · suivi\n{msg}"
    if ev["type"] == "exit":
        rr = ev["trade"]["realized"]
        msg += "\n" + ("👍 Ce trade était gagnant" if rr > 1e-4 else "👎 Ce trade était perdant" if rr < -1e-4
                       else "➖ Ce trade finit à zéro")
    return msg


def journal_exit(state, cfg, e, tf, method, dec, tid=None):
    """Enregistre la sortie d'un trade (envoyé ou écarté) et prévient si le stop journalier est atteint.
    `r1` / `r3` = ton résultat si tu l'as pris avec 1 ou 3 positions (bouton répondu avant ou après la fin)."""
    tr = e["trade"]
    if dec in SENT_DECISIONS or dec in FILTERED_DECISIONS:
        state["journal"].append(
            dict(t=e["time"].isoformat(), week=week_id(e["time"]), tf=tf, dir=tr["dir"], method=method,
                 r=round(tr["realized"], 4), kind=e["kind"], ok=dec in SENT_DECISIONS, dec=dec,
                 nv=sum(tr["votes"]) if tr.get("votes") else None, news=bool(tr.get("news")),
                 tid=tid, r1=r_positions(tr, e["kind"], 1, cfg), r3=r_positions(tr, e["kind"], 3, cfg))
        )
    if dec in SENT_DECISIONS and cfg.get("daily_stop", True):
        day = ny_day(pd.DatetimeIndex([e["time"]]))[0]
        day_r = sum(j["r"] for j in state["journal"] if j.get("ok", True) and j["tf"] == tf
                    and j.get("method", "confluence") == method
                    and ny_day(pd.DatetimeIndex([pd.Timestamp(j["t"])]))[0] == day)
        if day_r <= -cfg.get("daily_stop_r", 3.0) and day_r - tr["realized"] > -cfg.get("daily_stop_r", 3.0):
            send(f"⛔ XAUUSD {tf} · {METHOD_LABEL[method]} : stop journalier atteint ({day_r:+.2f}R). "
                 "Plus de signaux aujourd'hui pour cette méthode sur cette unité de temps.")


def add_followed(state, tf, t, dec, checked):
    """Enregistre le trade avec ses prix FIGÉS : le suivi ne dépend plus d'un nouveau calcul des signaux passés."""
    tid = tid_of(tf, method_of(t), t["opened"])
    state["decisions"][tid] = dec
    if dec in SENT_DECISIONS or dec in FILTERED_DECISIONS:
        state.setdefault("suivis", {})[tid] = dict(tf=tf, dec=dec, checked=checked.isoformat(), trade=_trade_to_json(t))
        executer_auto(cfg_now(), state, tid, t, dec)


def follow_trades(df5, cfg, state, source):
    """Suit chaque trade enregistré sur les bougies 5m clôturées, puis sur la cotation XAUUSD du moment.
    Dès que le SL est touché (ou le TP3), un seul message final part et le trade est supprimé du suivi :
    aucun TP ni aucune mise à jour ne peut plus arriver ensuite."""
    suivis = state.setdefault("suivis", {})
    now = pd.Timestamp.now(tz="UTC")
    for tid in list(suivis):
        st = suivis[tid]
        t, tf, dec = _trade_from_json(st["trade"]), st["tf"], st["dec"]
        method = method_of(t)
        since = pd.Timestamp(st["checked"])
        steps = []
        if df5 is not None:
            steps = [(ts, r.High, r.Low, False) for ts, r in df5[df5.index > since].iterrows()]
        tick = SPOT["bid"] if t["dir"] == 1 else SPOT["ask"]  # un achat se ferme au bid, une vente à l'ask
        if tick and spot_open_mask(pd.DatetimeIndex([now]))[0]:
            steps.append((now, tick, tick, True))
        closed = False
        for ts, hi, lo, live in steps:
            evs, closed = manage_bar(t, hi, lo, ts, cfg)
            for e in evs:
                if e["type"] in ("tp1", "tp2") and closed:
                    continue
                if followed(dec, cfg):
                    msg, kb = followup(e, tid, dec, tf, cfg, source, state), None
                    n = state.get("pris", {}).get(tid)
                    if n is not None and e["type"] in ("tp1", "tp2", "exit"):
                        msg += "\n" + pris_line(e["trade"], e.get("kind") if e["type"] == "exit" else None, n, cfg)
                    elif n is None and e["type"] == "exit":
                        msg += "\n👇 Tu l'as pris ? Réponds pour compter tes R :"
                        kb = pris_keyboard(tid, exec_btn=False)
                    send(msg, buttons=kb)
                suivre(cfg, state, tid, e)
                if e["type"] == "exit":
                    journal_exit(state, cfg, e, tf, method, dec, tid)
            if not live:
                st["checked"] = ts.isoformat()
            elif evs:  # vu en direct : la bougie en cours ne doit pas être relue avec le SL déplacé
                st["checked"] = max(pd.Timestamp(st["checked"]), now.floor("5min")).isoformat()
            if closed:
                break
        if closed or (dec in SILENT_DECISIONS and now - t["opened"] > pd.Timedelta(days=7)):
            del suivis[tid]
            continue
        st["trade"] = _trade_to_json(t)
        friday_warning(t, tf, cfg, state)


def scan_method(df, x, tf, method, cfg, source, state):
    """Cherche un nouveau signal sur les bougies clôturées depuis le dernier passage."""
    key = tf if method == "confluence" else f"{tf}|{method}"
    last_bar, prev = df.index[-1], state["last"].get(key)
    state["last"][key] = last_bar.isoformat()
    open_ = [v for v in state.get("suivis", {}).values() if v["tf"] == tf and method_of(v["trade"]) == method]
    busy = any(v["dec"] not in SILENT_DECISIONS for v in open_)
    cinq = any(sum(map(bool, v["trade"].get("votes") or [])) == 5 for v in open_)  # un 5/5 déjà ouvert
    print(f"{tf} {METHOD_LABEL[method]} : ok · dernière bougie {hhmm(last_bar)} · {source}" + (" · trade en cours" if busy else ""))
    if prev is None or cinq:
        return
    new = np.flatnonzero(df.index > pd.Timestamp(prev))
    for i in new[new >= len(df) - 2]:  # au plus 1 bougie de retard, sinon l'entrée n'est plus d'actualité
        row = x.iloc[i]
        sig = signal_of(row, method)
        if sig == 0:
            continue
        t = make_trade(row, df["Close"].iloc[i], df.index[i], sig, method, cfg)
        if t is None or (busy and sum(t["votes"]) < 5):  # comme au test : seul un 5/5 passe quand un trade moins bon est en cours
            continue
        tid = tid_of(tf, method, t["opened"])
        if i < len(df) - 1 and manage_bar(dict(t), df["High"].iloc[-1], df["Low"].iloc[-1], last_bar, cfg)[0]:
            state["decisions"][tid] = "TROP_TARD"
            print(f"{tf} {METHOD_LABEL[method]} : signal du {hhmm(t['opened'])} vu trop tard, non envoyé")
            continue
        try:
            events, _ = simulate(df.iloc[:i + 1], x.iloc[:i + 1], dict(cfg, daily_stop=False), method)
        except Exception as e:  # noqa: BLE001
            events = []
            print(f"{tf} : historique de la méthode impossible ({e})")
        dec = review_signal(df.iloc[:i + 1], x.iloc[:i + 1], t, tf, cfg, source, state, events)
        if dec in SILENT_DECISIONS and any(v["dec"] in SILENT_DECISIONS for v in open_):
            continue  # un seul suivi silencieux à la fois par méthode
        add_followed(state, tf, t, dec, t["opened"] + TIMEFRAMES[tf][3] - pd.Timedelta(minutes=5))
        if dec not in SILENT_DECISIONS:
            break


# ───────────────────────────── analyse du soir et point du matin ─────────────────────────────
PLAN_PROMPT = """Tu es un analyste professionnel de l'or (XAUUSD). Chaque soir, tu prépares le plan de la séance suivante pour un trader intraday français. Appuie-toi uniquement sur les données fournies (tendances D1/H4/H1, niveaux, positions des fonds publiées par la CFTC, calendrier économique, résultats récents du bot) et sur ces repères documentés : suivi de tendance (Moskowitz, Ooi & Pedersen 2012), ordres stop groupés autour des chiffres ronds et des niveaux évidents (Osler, Fed de New York), activité concentrée sur Londres et New York, élan plus fort les jours volatils (Gao et al. 2018).
Règles : n'invente aucun chiffre ni aucune nouvelle ; les titres de presse sont des pistes. Le biais suit la majorité : au moins 3 des 4 tendances (D1, momentum, H4, H1) du même côté, sinon « neutre » ; signale celle qui n'est pas d'accord. Donne des conditions précises et vérifiables (clôture H1 au-dessus de tel prix, rejet de tel niveau). Pour « lecons », regarde les trades du jour : qu'est-ce qui distinguait les gagnants des perdants ? Si l'échantillon est trop petit, dis-le.
Réponds UNIQUEMENT avec un objet JSON valide, en français simple :
{"biais": "achat" | "vente" | "neutre", "resume": "2 phrases maximum", "achat": "condition pour chercher un achat, avec prix", "vente": "condition pour chercher une vente, avec prix", "niveaux": ["prix : pourquoi", "... 5 maximum"], "eviter": "quand ne pas trader demain", "lecons": "1 phrase"}"""


def cot_gold():
    """Positions des fonds (managed money) sur l'or COMEX, publiées chaque semaine par la CFTC."""
    try:
        q = urllib.parse.urlencode({"$limit": 2, "cftc_contract_market_code": "088691", "$order": "report_date_as_yyyy_mm_dd DESC"})
        req = urllib.request.Request("https://publicreporting.cftc.gov/resource/72hh-3qpy.json?" + q, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            rows = json.loads(r.read().decode())
        net = [int(float(w["m_money_positions_long_all"])) - int(float(w["m_money_positions_short_all"])) for w in rows]
        return (f"Fonds (CFTC, au {rows[0]['report_date_as_yyyy_mm_dd'][:10]}) : position nette {net[0]:+,} contrats".replace(",", " ")
                + (f", variation sur une semaine {net[0] - net[1]:+,}".replace(",", " ") if len(net) > 1 else ""))
    except Exception as e:  # noqa: BLE001
        print(f"Positions CFTC indisponibles ({e})")
        return ""


def cadre_text(cadre):
    """État des stratégies de fond sur la dernière bougie 1h."""
    h1 = cadre["h1"].iloc[-30:].copy()
    x = pd.DataFrame(index=h1.index)
    add_cadre(h1, x, cadre)
    r = x.iloc[-1]
    w = {1: "haussière", -1: "baissière", 0: "neutre"}
    return r, (f"Tendance D1 {w[int(r['vD1'])]} · momentum 60 jours {'positif' if r['vMom'] > 0 else 'négatif' if r['vMom'] < 0 else 'nul'} · "
               f"H4 {w[int(r['vH4'])]} · H1 {w[int(r['vH1'])]}")


def bias_of(r):
    """Sens à privilégier : au moins 3 des 4 tendances (D1, momentum, H4, H1) du même côté."""
    n = [r["vD1"], r["vMom"], r["vH4"], r["vH1"]]
    return 1 if n.count(1) >= 3 else -1 if n.count(-1) >= 3 else 0


def calendar_between(a, b):
    out = []
    for n in fetch_news():
        if n.get("country") != "USD" or n.get("impact") not in ("High", "Medium"):
            continue
        try:
            nt = pd.Timestamp(n["date"]).tz_convert("UTC")
        except Exception:  # noqa: BLE001
            continue
        if a <= nt < b:
            fc, pv = n.get("forecast"), n.get("previous")
            det = ", ".join(x for x in (f"attendu {fc}" if fc else "", f"avant {pv}" if pv else "") if x)
            out.append(f"- {nt.tz_convert(PARIS).strftime('%H:%M')} {'🔴' if n['impact'] == 'High' else '🟠'} {n.get('title', '?')}"
                       + (f" ({det})" if det else ""))
    return out


def recent_results(state, since):
    js = [j for j in state.get("journal", []) if pd.Timestamp(j["t"]) >= since]
    g = {}
    for j in js:
        g.setdefault((j["tf"], j.get("method") or "confluence", "envoyé" if j.get("dec") not in SILENT_DECISIONS else "silencieux"), []).append(j["r"])
    return [f"- {METHOD_LABEL.get(m, m)} {tf} ({k}) : {len(r)} trades, {sum(1 for v in r if v > 0)} avec TP1 atteint, {sum(r):+.2f}R"
            for (tf, m, k), r in sorted(g.items())]


def candles_text(cadre):
    """Bougies D1 et H4 récentes, pour les analyses du soir et du matin."""
    fmt = lambda z: [f"{a.Open:.1f},{a.High:.1f},{a.Low:.1f},{a.Close:.1f}" for a in z.itertuples()]
    h4 = resample_ohlc_off(cadre["h1"], "4h", "2h").iloc[-30:]
    return (["", "30 dernières séances D1 (open,high,low,close) :"] + fmt(cadre["days"].iloc[-30:])
            + ["", "30 dernières bougies H4 (open,high,low,close) :"] + fmt(h4))


def evening_analysis(cadre, cfg, state, force=False):
    """Analyse du soir : D1 → H4 → H1, niveaux, CFTC, calendrier du lendemain, bilan du jour. Gardée en mémoire et
    relue par Claude avant chaque trade du lendemain."""
    now = pd.Timestamp.now(tz="UTC")
    p = now.tz_convert(PARIS)
    if not force and (p.day_of_week in (4, 5) or p.hour * 60 + p.minute < hm(cfg.get("evening_analysis_paris", "21:30"))
                      or state.get("plan", {}).get("fait") == p.date().isoformat()):
        return
    r, txt = cadre_text(cadre)
    h1, days = cadre["h1"], cadre["days"]
    last = float(h1["Close"].iloc[-1])
    wk = days.iloc[-5:]
    tomorrow = p.normalize() + pd.Timedelta(days=1)
    cal = calendar_between(tomorrow.tz_convert("UTC"), (tomorrow + pd.Timedelta(days=1)).tz_convert("UTC"))
    ph, pl = swing_levels(h1, 120)
    ctx = [f"Prix actuel : {px(last)} · {p.strftime('%A %d/%m %H:%M')} (Paris)", txt,
           f"ATR journalier : {r['dATR']:.1f} $ · range du jour : {r['usedR']:.2f} ATR · ADX 1h : {r['adxH1']:.0f}",
           f"Séance en cours : haut {px(days['High'].iloc[-1])}, bas {px(days['Low'].iloc[-1])}",
           f"Séance précédente : haut {px(days['High'].iloc[-2])}, bas {px(days['Low'].iloc[-2])}, clôture {px(days['Close'].iloc[-2])}",
           f"5 dernières séances : haut {px(wk['High'].max())}, bas {px(wk['Low'].min())}",
           "Sommets H1 récents : " + ", ".join(px(v) for v in ph.values[-6:]), "Creux H1 récents : " + ", ".join(px(v) for v in pl.values[-6:]),
           cot_gold(), official_figures(), "", "Annonces USD de demain :"] + (cal or ["- aucune annonce importante (ou calendrier indisponible)"])
    ctx += ["", "Titres de presse :"] + (gold_headlines(24, 8) or ["- aucun"])
    ctx += ["", "Trades du bot clôturés ces dernières 24 h :"] + (recent_results(state, now - pd.Timedelta(hours=24)) or ["- aucun"])
    ctx += ["", "Trades du bot sur 30 jours :"] + (recent_results(state, now - pd.Timedelta(days=30)) or ["- aucun"])
    ctx += candles_text(cadre)
    plan, err = call_claude(cfg, PLAN_PROMPT, [{"type": "text", "text": "\n".join(ctx)}], 2000, need="resume")
    tries = state.get("plan_essais", 0) + 1
    if plan is None:
        print(f"Analyse du soir : {err}")
        state["plan_essais"] = tries
        if tries < 3 and not force:
            return  # nouvel essai au passage suivant
        plan = {"resume": "Analyse Claude indisponible ce soir, voici seulement l'état des stratégies."}
    b = bias_of(r)
    plan["biais"] = "achat" if b == 1 else "vente" if b == -1 else "neutre"  # le biais vient des stratégies, pas d'une opinion
    plan.update(fait=p.date().isoformat(), votes=txt, quand=p.strftime("%d/%m %H:%M"))
    state["plan"], state["plan_essais"] = plan, 0
    ic = {"achat": "🟢 ACHAT", "vente": "🔴 VENTE", "neutre": "⚪ NEUTRE (les stratégies ne sont pas d'accord)"}[plan["biais"]]
    out = [f"🌙 *Analyse du soir XAUUSD* — prix {pxr(last)}", "", f"Sens à privilégier : *{ic}*", txt, "", f"🧠 {plan['resume']}"]
    for k, lab in (("achat", "🟢 Achat"), ("vente", "🔴 Vente")):
        if plan.get(k):
            out += ["", f"{lab} : {plan[k]}"]
    if plan.get("niveaux"):
        out += ["", "📍 Niveaux :"] + [f"• {n}" for n in plan["niveaux"][:5]]
    if cal:
        out += ["", "📅 Annonces USD demain :"] + [c[2:] for c in cal]
    if plan.get("eviter"):
        out += ["", f"⚠️ À éviter : {plan['eviter']}"]
    if plan.get("lecons"):
        out += ["", f"📝 Leçon du jour : {plan['lecons']}"]
    out += ["", "Aucun trade entre minuit et 8h. C'est un plan, pas un signal : attends le message PRÉVISION."]
    send("\n".join(out))


MORNING_PROMPT = """Tu es un analyste professionnel de l'or (XAUUSD). Il est 8h à Paris : tu écris le récapitulatif de la journée pour un trader intraday français qui veut tout comprendre en une minute. Appuie-toi uniquement sur les données fournies.
Règles : n'invente aucun chiffre, aucune heure ni aucune nouvelle ; les titres de presse sont des pistes. Le sens à privilégier est déjà calculé par les stratégies : explique-le, ne le change pas. Dis ce que la nuit a changé par rapport à l'analyse du soir. Les plus hauts et plus bas de l'Asie et de la veille sont des zones où les ordres stop se regroupent : dis lesquels sont encore intacts et ce qu'indiquerait une cassure ou un rejet. Pour les annonces, rappelle qu'un chiffre US plus fort que prévu pèse en général sur l'or (dollar et taux plus hauts), et l'inverse ; un chômage plus haut que prévu soutient l'or. Les scénarios sont conditionnels : personne ne sait à l'avance ce que fera le marché.
Phrases courtes, français simple. Réponds UNIQUEMENT avec un objet JSON valide :
{"resume": "3 phrases maximum : situation, ce que la nuit a changé, ce qui peut faire bouger l'or aujourd'hui", "londres": "1 phrase : à quoi s'attendre le matin", "new_york": "1 phrase : à quoi s'attendre l'après-midi, avec l'annonce principale s'il y en a une", "achat": "condition précise pour un achat, avec prix", "vente": "condition précise pour une vente, avec prix", "eviter": "quand ne pas trader aujourd'hui"}"""


def morning_levels(cadre, p):
    """Niveaux du jour : Asie (0h-8h Paris), veille, semaine, et ce qui a déjà été dépassé cette nuit."""
    h1, days = cadre["h1"], cadre["days"]
    t0 = p.normalize().tz_convert("UTC")
    t8 = (p.normalize() + pd.Timedelta(hours=8)).tz_convert("UTC")
    night = h1[(h1.index >= t0) & (h1.index < t8)]
    today = day_ord(pd.DatetimeIndex([pd.Timestamp.now(tz="UTC")]))[0]
    done = days[days.index < today]
    prev = done.iloc[-1]
    monday = today - (today - 1) % 7  # ordinal 1 = lundi
    week = days[days.index >= monday]
    if len(week) and week.index[0] == today and len(week) == 1:
        week, wname = done[(done.index >= monday - 7)], "Semaine passée"
    else:
        wname = "Semaine en cours"
    return dict(last=float(h1["Close"].iloc[-1]), asia=(float(night["High"].max()), float(night["Low"].min())) if len(night) else None,
                pdh=float(prev["High"]), pdl=float(prev["Low"]), pdc=float(prev["Close"]),
                week=(float(week["High"].max()), float(week["Low"].min())), wname=wname)


def morning_note(cadre, cfg, state, force=False):
    """Récapitulatif du matin (1er passage après 8h) : sens du jour, Asie, niveaux, annonces, scénarios, trades en cours."""
    now = pd.Timestamp.now(tz="UTC")
    p = now.tz_convert(PARIS)
    day = p.date().isoformat()
    end = hm(cfg.get("quiet_hours_paris", ["00:00", "08:00"])[1])
    if not force and (not cfg.get("morning_note", True) or p.day_of_week >= 5
                      or not end <= p.hour * 60 + p.minute < end + 120 or state.get("matin") == day):
        return
    r, txt = cadre_text(cadre)
    lv = morning_levels(cadre, p)
    last, b = lv["last"], bias_of(r)
    midnight = p.normalize().tz_convert("UTC")
    cal = calendar_between(midnight, (p.normalize() + pd.Timedelta(days=1)).tz_convert("UTC"))
    cal_ok = bool(fetch_news())
    heads = gold_headlines(14, 8)
    sweep = []
    if lv["asia"]:
        hi, lo = lv["asia"]
        if hi > lv["pdh"]:
            sweep.append("plus haut de la veille dépassé cette nuit")
        if lo < lv["pdl"]:
            sweep.append("plus bas de la veille dépassé cette nuit")
    side = {1: "ACHAT", -1: "VENTE", 0: "NEUTRE"}[b]
    n_ok = [r["vD1"], r["vMom"], r["vH4"], r["vH1"]].count(b) if b else 0
    open_ = [v for v in state.get("suivis", {}).values() if followed(v["dec"], cfg)]
    nj = [j for j in state["journal"] if j.get("dec") == "NUIT" and pd.Timestamp(j["t"]) >= midnight]

    ctx = [f"{p.strftime('%A %d/%m %H:%M')} (Paris) · prix {px(last)}", f"Sens à privilégier (stratégies) : {side}. {txt}",
           f"ATR journalier {r['dATR']:.1f} $ · ADX 1h {r['adxH1']:.0f}",
           (f"Asie (0h-8h Paris) : haut {px(lv['asia'][0])}, bas {px(lv['asia'][1])}" if lv["asia"] else "Asie : pas de données")
           + (" · " + ", ".join(sweep) if sweep else " · haut et bas de la veille non dépassés cette nuit"),
           f"Veille : haut {px(lv['pdh'])}, bas {px(lv['pdl'])}, clôture {px(lv['pdc'])}",
           f"{lv['wname']} : haut {px(lv['week'][0])}, bas {px(lv['week'][1])}",
           "", plan_for_prompt(state) or "Pas d'analyse du soir.", "", "Annonces USD du jour :"]
    ctx += cal or ["- aucune annonce importante" if cal_ok else "- calendrier indisponible"]
    ctx += ["", "Titres de presse de la nuit :"] + (heads or ["- aucun"]) + candles_text(cadre)
    plan, err = call_claude(cfg, MORNING_PROMPT, [{"type": "text", "text": "\n".join(ctx)}], 2000, need="resume")
    if plan is None:
        print(f"Récapitulatif du matin : {err}")
        state["matin_essais"] = state.get("matin_essais", 0) + 1
        if state["matin_essais"] < 3 and not force:
            return  # nouvel essai au passage suivant
        plan = {"resume": "Analyse Claude indisponible ce matin : voici les données du jour."}
    state["matin"], state["matin_essais"] = day, 0

    jours = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
    dist = lambda v: f"{v - last:+.0f} $"
    hier = "de vendredi" if p.day_of_week in (0, 6) else "d'hier"
    out = [f"☀️ *Récap du matin XAUUSD* — {jours[p.day_of_week]} {p.strftime('%d/%m')}", f"Prix : *{pxr(last)}* ({usd(last - lv['pdc'])} depuis la clôture {hier})", "",
           f"🧭 *Sens du jour : {({1: '🟢 ACHAT', -1: '🔴 VENTE', 0: '⚪ NEUTRE'})[b]}*" + (f" ({n_ok} tendances sur 4)" if b else " (pas de majorité)"), txt,
           "", f"🧠 {plan['resume']}", "", "🌏 *Asie (0h-8h)*"]
    if lv["asia"]:
        hi, lo = lv["asia"]
        out += [f"• Asian High : {pxr(hi)} ({dist(hi)})", f"• Asian Low : {pxr(lo)} ({dist(lo)})", f"• Range : {hi - lo:.0f} $" + (f" · {', '.join(sweep)}" if sweep else "")]
    else:
        out.append("• pas de données cette nuit")
    out += ["", "📍 *Niveaux du jour*", f"• Haut {hier} : {pxr(lv['pdh'])} ({dist(lv['pdh'])})", f"• Bas {hier} : {pxr(lv['pdl'])} ({dist(lv['pdl'])})",
            f"• {lv['wname']} : {pxr(lv['week'][1])} - {pxr(lv['week'][0])}",
            f"• Chiffres ronds : {np.floor(last / 50) * 50:.0f} et {np.floor(last / 50) * 50 + 50:.0f}",
            f"• Amplitude habituelle d'une journée : environ {r['dATR']:.0f} $", "", "📅 *News du jour (USD, heure de Paris)*"]
    if cal:
        out += ["• " + c[2:] for c in cal]
        out.append("_Chiffre US plus fort que prévu : l'or baisse en général. Plus faible : il monte. Chômage : l'inverse._")
        if any("🔴" in c for c in cal):
            out.append(f"⛔ Pas de trade dans les {cfg.get('news_block_minutes', 30)} min avant une annonce 🔴")
    else:
        out.append("• aucune annonce importante" if cal_ok else "• calendrier indisponible ce matin : vérifie-le avant de trader")
    if plan.get("londres") or plan.get("new_york"):
        out += ["", "🕐 *Déroulé possible*"] + [f"• {a} : {plan[k]}" for a, k in (("Londres (9h)", "londres"), ("New York (14h30)", "new_york")) if plan.get(k)]
    if plan.get("achat") or plan.get("vente"):
        out += ["", "🎯 *Scénarios*"] + [f"• {a} : {plan[k]}" for a, k in (("🟢 Achat si", "achat"), ("🔴 Vente si", "vente")) if plan.get(k)]
    if plan.get("eviter"):
        out += ["", f"⚠️ À éviter : {plan['eviter']}"]
    if open_:
        out += ["", "📂 *Trades en cours*"]
        for v in open_[:6]:
            t = v["trade"]
            out.append(f"• {'ACHAT' if t['dir'] == 1 else 'VENTE'} {v['tf']} {METHOD_LABEL[method_of(t)]} : entrée {pxr(t['entry'])}, SL {pxr(t['stop'])}"
                       + (", TP2 touché" if t["hit2"] else ", TP1 touché" if t["hit1"] else ""))
    if nj:
        out += ["", f"🌙 Signaux de la nuit non envoyés : {len(nj)} terminé{'s' if len(nj) > 1 else ''} ({sum(j['r'] for j in nj):+.2f}R)"]
    out += ["", "Ce sont des scénarios, pas des signaux : attends le message PRÉVISION."]
    send("\n".join(out))
    if plan.get("achat") and state.get("plan"):  # les trades du jour sont jugés avec l'analyse la plus récente
        state["plan"].update(biais=side.lower(), resume=plan["resume"], achat=plan.get("achat"), vente=plan.get("vente"),
                             eviter=plan.get("eviter"), votes=txt, quand=p.strftime("%d/%m %H:%M"))


def plan_for_prompt(state):
    pl = state.get("plan")
    if not pl or pl.get("fait", "") < (pd.Timestamp.now(tz=PARIS) - pd.Timedelta(days=3)).date().isoformat():
        return ""
    return "\n".join([f"Dernière analyse de fond (préparée le {pl.get('quand')}) : biais {pl['biais']}. {pl.get('resume', '')}",
                      f"- Achat si : {pl.get('achat', '-')}", f"- Vente si : {pl.get('vente', '-')}",
                      f"- Niveaux : {' ; '.join(pl.get('niveaux', [])[:5]) or '-'}", f"- À éviter : {pl.get('eviter', '-')}"])


def friday_warning(trade, tf, cfg, state):
    """Price Alerts : rappel avant la fermeture du vendredi pour un trade envoyé encore ouvert."""
    tid = tid_of(tf, method_of(trade), trade["opened"])
    now_ny = pd.Timestamp.now(tz="UTC").tz_convert(NY)
    warn_at = hm(cfg.get("friday_close_warning_ny", "16:30"))
    warned = state.setdefault("warned", [])
    if (state["decisions"].get(tid) in ACTION_DECISIONS and now_ny.day_of_week == 4
            and now_ny.hour * 60 + now_ny.minute >= warn_at and tid not in warned):
        side = "ACHAT" if trade["dir"] == 1 else "VENTE"
        send(f"⏰ *Fermeture du vendredi à 17:00 (New York)* : ton {side} XAUUSD {tf} · {METHOD_LABEL[method_of(trade)]} "
             f"ouvert {hhmm(trade['opened'])} est toujours en cours. Ferme-le si tu ne veux pas le garder "
             f"tout le week-end (le lundi peut ouvrir avec un gap qui saute ton SL).")
        warned.append(tid)
        state["warned"] = warned[-50:]


def kraken_public(endpoint, params):
    url = f"https://api.kraken.com/0/public/{endpoint}?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=20) as r:
        data = json.loads(r.read().decode())
    if data.get("error"):
        raise RuntimeError(f"Kraken {endpoint} : {data['error']}")
    return data["result"]


def _trade_to_json(t):
    return {k: (v.isoformat() if isinstance(v, pd.Timestamp) else v) for k, v in t.items()}


def _trade_from_json(t):
    t = dict(t)
    t["opened"] = pd.Timestamp(t["opened"])
    return t


BOT_VERSION = "4.1-boutons"


def load_cadre(cfg):
    """Bougies 1h + cadre D1/H4/H1. Si l'historique 1h est court (source de secours), complète avec le D1 et le H4 de Kraken."""
    raw, source = fetch("1h", cfg)
    h1 = prepare(raw, "1h")
    if len(set(day_ord(h1.index))) >= 75:
        return h1, build_cadre(h1), source
    d1 = fetch_kraken("1d")
    h4 = fetch_kraken("4h")
    h4 = h4[spot_open_mask(h4.index) & ((h4.index + pd.Timedelta("4h")) <= pd.Timestamp.now(tz="UTC"))]
    return h1, build_cadre(h1, d1, h4), source


def methods_for(tf, cfg):
    """Unités de temps de chaque méthode or : les seules gagnantes au test 2021-2026 avec un accord 5/5."""
    return [m for m, tfs in (("confluence", ["30m"]), ("tendance", ["1h"])) if tf in cfg.get(f"{m}_timeframes", tfs)]


def alerte(state, cle, texte):
    """Message de panne, au plus une fois par demi-journée."""
    jour = pd.Timestamp.now(tz=PARIS).strftime("%Y-%m-%d %p")
    if state.setdefault("alertes", {}).get(cle) != jour:
        state["alertes"][cle] = jour
        send(texte)


CLAVIER = {"keyboard": [[{"text": "💼 Compte live"}, {"text": "🏆 FTMO"}], [{"text": "⚡ Démo"}, {"text": "🧩 Stratégies"}, {"text": "📊 Bilan"}]],
           "resize_keyboard": True, "is_persistent": True}
NOUVEAU = "\n".join([
    "🆕 *Bot mis à jour (v4.1) : boutons sous tous les trades*", "",
    "❌ No trade · 1️⃣ 1 position · 3️⃣ 3 positions : ta réponse, pour compter tes R.",
    "⚡ Démo trade · 🏆 FTMO trade · 💼 Live trade : exécution immédiate sur ce compte.", "",
    "Ils sont maintenant aussi sous les trades Nasdaq et les stratégies de la démo.",
    "Un trade déjà pris automatiquement est coché ✅."])


def run_once(cfg, state):
    contexte(cfg, state)
    for c in ("ftmo", "live"):
        try:
            garde(cfg, state, c)
        except Exception as e:  # noqa: BLE001
            alerte(state, f"garde {c}", f"⚠️ {COMPTES[c]['titre']} : surveillance impossible ({str(e)[:150]}).")
    try:  # en premier : l'entrée doit suivre la clôture de la bougie de près
        run_moteur(cfg, state)
    except Exception as e:  # noqa: BLE001
        print(f"Moteur : erreur ({e})")
        alerte(state, "moteur", f"⚠️ Stratégies : {str(e)[:300]}. Je réessaie au prochain passage.")
    try:
        controle_live(cfg, state)
    except Exception as e:  # noqa: BLE001
        print(f"Contrôle du lot live impossible ({e})")
    save_state(state)
    update_spot_shift(state)
    old = state.get("version")
    if not state["last"]:
        send(f"🤖 Bot {cfg.get('symbol_name', 'XAUUSD')} démarré — unités de temps : {', '.join(cfg['timeframes'])}.", buttons=CLAVIER)
    elif old != BOT_VERSION:
        for k in ("meca", "carnet", "news_fait"):  # restes des stratégies retirées
            state.pop(k, None)
        send(NOUVEAU, buttons=CLAVIER)
    state["version"] = BOT_VERSION

    cadre = h1 = None
    src1 = ""
    try:
        h1, cadre, src1 = load_cadre(cfg)
        print("Cadre : " + cadre_text(cadre)[1])
        state["cadre_ko"] = 0
    except Exception as e:  # noqa: BLE001
        print(f"Cadre D1/H4/H1 indisponible ({e}) : aucun nouveau trade ne sera envoyé")
        state["cadre_ko"] = state.get("cadre_ko", 0) + 1
        if state["cadre_ko"] == 12:  # environ 1 h
            send("⚠️ Les prix de fond (D1/H4/H1) sont indisponibles depuis environ une heure : je n'envoie pas de nouveau trade tant que ça dure.")

    data = {}
    for tf in dict.fromkeys(["5m"] + list(cfg["timeframes"])):
        if tf not in TIMEFRAMES:
            print(f"{tf} : unité de temps non gérée ({list(TIMEFRAMES)})")
            continue
        try:
            if tf == "1h" and h1 is not None:
                df, source = h1, src1
            else:
                raw, source = fetch(tf, cfg)
                df = prepare(raw, tf)
            data[tf] = (df, source)
        except Exception as e:  # noqa: BLE001
            print(f"{tf} : ignoré ({e})")

    # 1) les trades en cours d'abord : TP / SL
    try:
        follow_trades(data["5m"][0] if "5m" in data else None, cfg, state, data["5m"][1] if "5m" in data else "cotation XAUUSD")
    except Exception as e:  # noqa: BLE001
        print(f"Suivi des trades : erreur ({e})")

    # 2) annonce récente ? sens pour l'or (un trade contre ce sens est bloqué)
    try:
        update_news(data["5m"][0] if "5m" in data else None, cfg, state)
    except Exception as e:  # noqa: BLE001
        print(f"News : erreur ({e})")

    # 3) nouveaux signaux
    for tf in cfg["timeframes"]:
        if tf not in data or cadre is None:
            continue
        df, source = data[tf]
        if len(df) < cfg["ema_slow"] + 50:
            print(f"{tf} : pas assez d'historique ({len(df)} bougies)")
            continue
        try:
            x = compute(df, cfg, HTF[tf], cadre)
        except Exception as e:  # noqa: BLE001
            print(f"{tf} : calcul impossible ({e})")
            continue
        for method in methods_for(tf, cfg):
            try:
                scan_method(df, x, tf, method, cfg, source, state)
            except Exception as e:  # noqa: BLE001
                print(f"{tf} {METHOD_LABEL[method]} : erreur ({e})")
    # 4) analyses du soir et du matin
    if cadre is not None:
        for fn in (evening_analysis, morning_note):
            try:
                fn(cadre, cfg, state)
            except Exception as e:  # noqa: BLE001
                print(f"{fn.__name__} : erreur ({e})")
    check_commands(cfg, state)
    maybe_weekly_report(state, cfg)
    save_state(state)


def run_test(cfg, state=None):
    """Bilan de santé complet sur les prix actuels, déclenché par /test sur Telegram (ou python bot.py --test).
    Vérifie Telegram, les données, les indicateurs, la Time Machine, le contrôle du risque, le calendrier,
    les titres de presse et Claude (sur un FAUX signal clairement marqué TEST). N'ouvre aucun trade."""
    ok_list, lines = [], []

    def item(ok, name, detail=""):
        ok_list.append(ok)
        icon = "✅" if ok is True else ("⚠️" if ok is None else "❌")
        lines.append(f"{icon} {name}" + (f" : {detail}" if detail else ""))

    contexte(cfg, state if state is not None else {})
    send("🧪 *Test lancé* : je vérifie toutes les fonctionnalités, réponse complète dans un instant…")
    item(True, "Telegram", "le bot peut t'écrire et lire tes commandes")
    update_spot_shift(state if state is not None else {})
    item(True if SPOT["hl_ok"] else None, "Calage des prix", f"GOLD {SPOT['hl_txt']} · PAXG {SPOT['txt']}")

    tf = "30m"
    df = x = events = None
    for t_ in cfg["timeframes"]:
        try:
            raw, source = fetch(t_, cfg)
            d_ = prepare(raw, t_)
            age = (pd.Timestamp.now(tz="UTC") - d_.index[-1]).total_seconds() / 60
            fresh = age < 30
            ny = pd.Timestamp.now(tz="UTC").tz_convert(NY)
            closed = not spot_open_mask(pd.DatetimeIndex([pd.Timestamp.now(tz="UTC")]))[0]
            detail = f"{source} · dernière bougie {hhmm(d_.index[-1])} · {len(d_)} bougies"
            if closed:
                detail += " (marché fermé, normal)"
            item(True if (fresh or closed) else None, f"Prix {t_}", detail + ("" if fresh or closed else f" · ⚠️ en retard de {age:.0f} min"))
            if t_ == tf:
                df = d_
        except Exception as e:  # noqa: BLE001
            item(False, f"Prix {t_}", str(e)[:150])

    t = cadre = None
    try:
        _, cadre, _ = load_cadre(cfg)
        item(True, "Cadre multi-stratégies", cadre_text(cadre)[1])
    except Exception as e:  # noqa: BLE001
        item(False, "Cadre multi-stratégies", str(e)[:150])
    if df is not None and len(df) >= cfg["ema_slow"] + 50:
        try:
            x = compute(df, cfg, HTF[tf], cadre)
            events, open_trade = simulate(df, x, dict(cfg, daily_stop=False))
            n_sig = sum(1 for e in events if e["type"] == "entry")
            n_orb = sum(1 for e in events if e["type"] == "entry" and e["trade"]["trigger"].startswith("ORB"))
            row = x.iloc[-1]
            item(True, f"Indicateur Confluence Pro {tf}",
                 f"score live ACHAT {int(row['scoreL'])}/5 · VENTE {int(row['scoreS'])}/5 · {n_sig} signaux sur l'historique"
                 f" dont {n_orb} cassures du range d'ouverture"
                 + (f" · trade en cours ({'ACHAT' if open_trade['dir'] == 1 else 'VENTE'})" if open_trade else ""))
            last = df.index[-1]
            d = 1 if row["scoreL"] >= row["scoreS"] else -1
            e, atr = float(df["Close"].iloc[-1]), float(row["atr"])
            sl = float(row["structL"] if d == 1 else row["structS"])
            sl = stop_level(e, sl, d, row, cfg)
            risk = abs(e - sl)
            p3 = 1 - cfg["tp1_percent"] / 100 - min(cfg["tp2_percent"], 100 - cfg["tp1_percent"]) / 100
            t = dict(votes=votes_of(row, d), dir=d, entry=e, stop=sl, sl0=sl, risk=risk, tp1=e + d * cfg["tp1_r"] * risk,
                     tp2=e + d * cfg["tp2_r"] * risk, tp3=e + d * cfg["tp3_r"] * risk, hit1=False, hit2=False,
                     remaining=1.0, realized=0.0, stop_r=-1.0, has_tp3=p3 > 1e-4, opened=last, trigger="Pullback",
                     score=int(row["scoreL"] if d == 1 else row["scoreS"]),
                     checks=[bool(row[k + ("L" if d == 1 else "S")]) for k in ("c1", "c2", "c3", "c4")] + [bool(row["c5"])])
        except Exception as e:  # noqa: BLE001
            item(False, "Indicateur Confluence Pro", str(e)[:150])
    elif df is not None:
        item(False, "Indicateur Confluence Pro", f"pas assez de bougies ({len(df)})")

    tm_txt, risk_txt = "", ""
    if t is not None:
        try:
            tm = time_machine(df, t, tf, cfg, events)
            mc = tm["mc"]
            tm_txt = format_tm(tm, t, tf)
            item(True if mc else None, "Time Machine",
                 f"{tm['n_sims']} séances simulées · TP1 avant SL {mc['tp1'] * 100:.0f} %" if mc else "pas assez d'historique")
        except Exception as e:  # noqa: BLE001
            item(False, "Time Machine", str(e)[:150])
        try:
            passed, risk_txt = risk_check(t, tf, cfg, state or {"decisions": {}, "journal": []}, df.index[-1])
            ps = position_size(t, cfg)
            item(True, "Contrôle du risque", f"{'PASS' if passed else 'BLOCK'} sur le faux signal · taille {ps['lots']:.2f} lot")
        except Exception as e:  # noqa: BLE001
            item(False, "Contrôle du risque", str(e)[:150])

    try:
        cal = fetch_news()
        item(True if cal else None, "Calendrier économique USD", f"{len(cal)} annonces cette semaine" if cal else "indisponible (le filtre d'annonces ne bloquera rien)")
    except Exception as e:  # noqa: BLE001
        item(None, "Calendrier économique USD", str(e)[:120])
    heads = gold_headlines()
    item(True if heads else None, "Titres de presse sur l'or", f"{len(heads)} titres sur 12 h" if heads else "aucun titre récent ou flux indisponible (pas grave)")

    verdict, png = None, None
    if not (os.getenv("ANTHROPIC_API_KEY") or "").strip():
        item(False, "Claude", "clé ANTHROPIC_API_KEY absente : vérifie le secret sur GitHub et .github/workflows/bot.yml")
    elif t is None:
        item(False, "Claude", "pas testé (pas de faux signal à analyser)")
    else:
        news, _ = news_around(df.index[-1])
        png = chart_png(df, x, t, tf, cfg)
        verdict, err = ask_claude(png, market_context(df, x, t, tf, news, tm_txt) + cas_semblables(t, tf, df.index[-1])
                                  + bilan_notes(state or {}), t, tf, cfg)
        if verdict is None:
            item(False, "Claude", err[:200])
        else:
            item(True, f"Claude ({cfg.get('ai_model', 'claude-sonnet-5-5')})",
                 f"a analysé le faux signal : {verdict['decision']} {verdict['note']}/10")

    try:
        item(True, "Comptes et stratégies", moteur_test(cfg, state if state is not None else {}))
        print("Test du moteur : " + lines[-1])
    except Exception as e:  # noqa: BLE001
        item(False, "Comptes et stratégies", str(e)[:300])
        print(f"Test du moteur : échec ({e})")

    item(True, "Réglages", f"{', '.join(cfg['timeframes'])} · capital {cfg['account_size']:g} $ · risque {cfg['risk_percent']:g} % "
                           f"· Claude {'activé' if cfg.get('ai_review', True) else 'désactivé'} · version {BOT_VERSION}")
    if state is not None:
        sent = sum(1 for v in state.get("decisions", {}).values() if v in SENT_DECISIONS)
        item(True, "Mémoire du bot", f"{sent} signaux envoyés · {len(state.get('journal', []))} trades au journal")

    n_bad = sum(1 for o in ok_list if o is False)
    n_warn = sum(1 for o in ok_list if o is None)
    head = ("🟢 *Tout fonctionne*" if not n_bad and not n_warn else
            "🟡 *Tout fonctionne, avec des avertissements*" if not n_bad else
            f"🔴 *{n_bad} problème(s) trouvé(s)*")
    send(f"🧪 *Résultat du test* — {hhmm(pd.Timestamp.now(tz='UTC'))}\n{head}\n\n" + "\n".join(lines))
    if t is not None:
        if png:
            send_photo(png, "🧪 TEST : graphique envoyé à Claude (faux signal)")
        send("🧪 *FAUX signal de test sur les prix actuels : ne pas trader*\n\n" + format_signal(t, tf, cfg, verdict),
             buttons=pris_keyboard("TEST|or"))


# ───────────────────────────── commandes Telegram (/test, /aide) ─────────────────────────────
HELP = ("🤖 *Commandes du bot*\n"
        "💼 /live : compte réel (activer, éteindre, solde, limites)\n"
        "🏆 /ftmo : compte FTMO (solde, objectif, perte du jour et de la semaine)\n"
        "⚡ /demo : compte démo\n"
        "🧩 /strategies : stratégies de chaque compte, trades en cours, résultats\n"
        "📊 /bilan : bilan de la semaine, et résultats réels de la semaine et du mois\n"
        "/r : tes R de la semaine (trades que tu as pris : 1 ou 3 positions)\n"
        "/matin : récapitulatif du jour (sens, Asie, niveaux, news, scénarios)\n"
        "/plan : refait l'analyse du soir maintenant\n"
        "/test : vérifie toutes les fonctionnalités, sans aucun ordre\n"
        "/aide : cette liste\n"
        "Réponse en quelques secondes la plupart du temps, 5 minutes au maximum.")


def check_commands(cfg, state, wait=0):
    """Lit les messages envoyés au bot depuis le dernier passage et répond aux commandes de TON chat uniquement.
    `wait` > 0 : attend jusqu'à `wait` secondes un nouveau message (écoute rapide du bouton ⚡). Retourne le nombre de messages lus."""
    token = (os.getenv("TELEGRAM_TOKEN") or "").strip()
    chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not (token and chat):
        return
    try:
        q = urllib.parse.urlencode({"offset": state.get("tg_offset", 0), "timeout": int(wait),
                                    "allowed_updates": json.dumps(["message", "callback_query"])})
        worker = (cfg.get("worker_url") or "").rstrip("/")
        if worker:  # boutons rapides : Telegram envoie tout au Worker Cloudflare, on relève sa boîte
            key = hashlib.sha256(f"lecture:{token}".encode()).hexdigest()
            req = urllib.request.Request(f"{worker}/updates?{q}",
                                         headers={"Authorization": f"Bearer {key}", "User-Agent": "bot-xauusd"})
        else:
            req = f"https://api.telegram.org/bot{token}/getUpdates?{q}"
        with urllib.request.urlopen(req, timeout=30 + int(wait)) as r:
            updates = json.loads(r.read().decode()).get("result", [])
    except Exception as e:  # noqa: BLE001
        print(f"Telegram : lecture des commandes impossible ({e})")
        if wait:
            time.sleep(5)
        return 0
    now = time.time()
    todo = []
    for u in updates:
        state["tg_offset"] = u["update_id"] + 1
        cq = u.get("callback_query")
        if cq:  # bouton No trade / 1 position / 3 positions (pas de limite d'âge : tu peux répondre plus tard)
            cm = cq.get("message") or {}
            parts = (cq.get("data") or "").split("|", 2)
            if str(cm.get("chat", {}).get("id")) == chat and len(parts) == 3 and parts[0] == "p" and parts[1] in ("0", "1", "3"):
                if not cfg.get("worker_url"):  # sinon le Worker a déjà répondu au clic
                    tg_call("answerCallbackQuery", {"callback_query_id": cq["id"]})
                if parts[2].startswith("TEST"):
                    send(f"🧪 Bouton « {PRIS_TXT[int(parts[1])]} » OK : test, rien n'est compté.")
                else:
                    record_pris(state, cfg, parts[2], int(parts[1]), cm)
            elif str(cm.get("chat", {}).get("id")) == chat and parts[0] in ("x", "f", "v") and len(parts) >= 2:  # ⚡ démo, 🏆 FTMO, 💼 live
                c, tid = next(k for k, v in COMPTES.items() if v["bouton"] == parts[0]), (cq.get("data") or "")[2:]
                if not cfg.get("worker_url"):  # sinon le Worker a déjà répondu au clic
                    tg_call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "⏳ Exécution…"})
                print(f"Bouton : exécution {c} de {tid}")
                if now - cm.get("date", now) > 12 * 3600 and not tid.startswith("TEST"):
                    send(f"🚫 {COMPTES[c]['titre']} : ce trade a plus de 12 h, rien n'est exécuté.")
                else:
                    send(executer(cfg, state, c, tid, "bouton"))
                if cm.get("message_id"):
                    tg_call("editMessageReplyMarkup", {"chat_id": chat, "message_id": cm["message_id"], "reply_markup": json.dumps(
                        pris_keyboard(tid, state.get("pris", {}).get(tid), encore_jouable(state, tid)))})
                save_state(state)
            elif str(cm.get("chat", {}).get("id")) == chat and parts[0] == "l" and len(parts) == 2:  # 💼 activer / éteindre le compte live
                if not cfg.get("worker_url"):
                    tg_call("answerCallbackQuery", {"callback_query_id": cq["id"]})
                print(f"Compte live : {parts[1]}")
                txt, kb = live_action(cfg, state, parts[1])
                send(txt, buttons=kb)
                save_state(state)
            continue
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) != chat:
            continue  # seulement toi : les autres chats sont ignorés
        if now - m.get("date", 0) > 30 * 60:
            continue  # message trop ancien : on ne rejoue pas de vieilles commandes
        cmd = (m.get("text") or "").strip().lower().split("@")[0].lstrip("💼🏆⚡🧩📊/ ")
        cmd = {"compte live": "live", "démo": "demo", "stratégies": "strategies", "nasdaq": "strategies", "balke": "strategies", "mesr": "r", "pris": "r",
               "help": "aide", "start": "aide"}.get(cmd, cmd)
        if cmd in ("live", "ftmo", "demo", "strategies", "bilan", "r", "matin", "plan", "test", "aide"):
            todo.append(cmd)
    for c in dict.fromkeys(todo):  # une seule fois chaque commande
        print(f"Commande Telegram : /{c}")
        if c == "test":
            run_test(cfg, state)
        elif c == "bilan":
            maybe_weekly_report(state, cfg, force=True)
        elif c in ("demo", "ftmo"):
            send(statut(cfg, state, c))
        elif c == "live":
            txt, kb = live_message(cfg, state)
            send(txt, buttons=kb)
        elif c == "strategies":
            send(strategies_status(cfg, state))
        elif c == "r":
            send(my_r_report(state, cfg, week_id(pd.Timestamp.now(tz="UTC"))))
        elif c in ("plan", "matin"):
            try:
                (evening_analysis if c == "plan" else morning_note)(load_cadre(cfg)[1], cfg, state, force=True)
            except Exception as e:  # noqa: BLE001
                send(f"⚠️ Analyse impossible pour le moment ({str(e)[:150]}).")
        else:
            send(HELP, buttons=CLAVIER)
    return len(updates)


def listen(cfg, state):
    """Après le passage : écoute Telegram `ecoute_secondes` (boutons exécutés en quelques secondes) et surveille les pertes chaque minute."""
    if not any(compte_on(cfg, c) for c in COMPTES):
        return
    duree = float(cfg.get("ecoute_secondes", 180))
    end, garde_a = time.time() + duree, time.time() + 45
    print(f"Écoute de Telegram pendant {duree:.0f} s")
    while (left := end - time.time()) > 3:
        if check_commands(cfg, state, wait=min(25, int(left))):
            save_state(state)
        if time.time() > garde_a:
            garde_a = time.time() + 60
            for c in ("ftmo", "live"):
                try:
                    garde(cfg, state, c)
                except Exception as e:  # noqa: BLE001
                    print(f"Garde {c} : {e}")
        if cfg.get("worker_url"):
            time.sleep(5)  # le Worker répond tout de suite (pas d'attente longue) : on le relève toutes les 5 s
    save_state(state)


def main():
    args = set(sys.argv[1:])
    state = load_state()
    if "--test" in args:
        run_test(json.load(open(CONFIG_FILE)), state)
        return
    if "--ftmo" in args:  # vérification de la connexion FTMO : lecture seule, aucun ordre
        cfg = json.load(open(CONFIG_FILE))
        contexte(cfg, state)
        msg = statut(cfg, state, "ftmo")
        ok = "Solde" in msg
        send(("✅ *Connexion FTMO vérifiée*\n" if ok else "❌ *Connexion FTMO impossible*\n") + msg)
        print("FTMO : connexion OK" if ok else "FTMO : " + msg)
        save_state(state)
        sys.exit(0 if ok else 1)
    if "--boutons" in args:  # faux trade pour essayer les boutons : aucun ordre
        cfg = json.load(open(CONFIG_FILE))
        contexte(cfg, state)
        send("🧪 *TEST DES BOUTONS — faux trade, ne pas trader*\n\n🟢 PRÉVISION BUY XAUUSD (test)\n"
             "Appuie sur chaque bouton : aucun ordre ne sera passé.", buttons=pris_keyboard("TEST|boutons"))
        save_state(state)
        listen(cfg, state)
        return
    if "--bilan" in args:
        maybe_weekly_report(state, json.load(open(CONFIG_FILE)), force=True)
        return
    if "--loop" not in args:
        cfg = json.load(open(CONFIG_FILE))
        run_once(cfg, state)
        listen(cfg, state)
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
