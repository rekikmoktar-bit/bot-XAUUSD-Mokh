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

Données : Binance XAUUSDT (temps réel) → Kraken PAXG/USD (temps réel) → Yahoo GC=F (retardé).

Utilisation :
  python bot.py            -> une vérification puis s'arrête (utilisé par GitHub)
  python bot.py --loop     -> tourne en continu, vérifie chaque minute
  python bot.py --bilan    -> envoie tout de suite le bilan de la semaine en cours
  python bot.py --test     -> bilan de santé complet (aussi en envoyant /test au bot sur Telegram)

Secrets (variables d'environnement) : TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, ANTHROPIC_API_KEY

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


def compute(df, cfg, htf_rule):
    c, h, l, o = df["Close"], df["High"], df["Low"], df["Open"]
    x = pd.DataFrame(index=df.index)
    x["emaF"] = ema(c, cfg["ema_fast"])
    x["emaM"] = ema(c, cfg["ema_mid"])
    x["emaS"] = ema(c, cfg["ema_slow"])
    x["atr"] = rma(true_range(df), cfg["atr_length"])
    tf = next((k for k, v in HTF.items() if v == htf_rule), "5m")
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
    add_ob_signals(df, x, cfg)
    add_ict_signals(df, x, cfg)
    return x


def add_ob_signals(df, x, cfg):
    """Méthode Smart Money (order blocks), bougie par bougie, sans regarder le futur :
    1. Structure : sommets/creux confirmés (fractales de `ob_swing` bougies de chaque côté).
    2. Une clôture au-delà du dernier sommet (creux) = cassure de structure : BOS, ou CHoCH si elle inverse la tendance.
    3. L'order block = la dernière bougie opposée (baissière pour un achat) avant l'impulsion qui a cassé la structure.
       Il doit être compact (≤ `ob_max_height_atr` ATR) et l'impulsion forte (≥ `ob_min_impulse_atr` ATR).
    4. Entrée au 1er retour du prix dans le bloc (bloc « frais »), sur une bougie de rejet qui clôture dans la
       moitié favorable du bloc, au plus `ob_confirm_bars` bougies après le 1er contact.
       Le bloc est annulé si une bougie clôture à travers, ou s'il est trop vieux (`ob_max_age` bougies).
    5. SL derrière le bloc (+ `sl_buffer_atr` ATR). Points de confluence : tendance UT sup. (obligatoire par défaut),
       FVG dans l'impulsion, retour d'au moins 50 % de l'impulsion (zone discount/premium de Fibonacci),
       volume de l'impulsion au-dessus de la moyenne, EMA 50/200 dans le sens du trade."""
    n = len(df)
    O, H, L, C = (df[k].to_numpy(dtype=float) for k in ("Open", "High", "Low", "Close"))
    atr = x["atr"].to_numpy(dtype=float)
    vol = df["Volume"].fillna(0).to_numpy(dtype=float)
    vol_sma = pd.Series(vol).rolling(cfg.get("volume_length", 20)).mean().to_numpy()
    c1L, c1S = x["c1L"].to_numpy(dtype=bool), x["c1S"].to_numpy(dtype=bool)
    emL = (x["emaM"] > x["emaS"]).to_numpy(dtype=bool)
    emS = (x["emaM"] < x["emaS"]).to_numpy(dtype=bool)
    k = int(cfg.get("ob_swing", 3))
    max_age = int(cfg.get("ob_max_age", 60))
    max_h = cfg.get("ob_max_height_atr", 1.5)
    min_imp = cfg.get("ob_min_impulse_atr", 1.5)
    confirm = int(cfg.get("ob_confirm_bars", 3))
    need_htf = bool(cfg.get("ob_require_htf", True))
    min_score = int(cfg.get("ob_min_score", 3))
    buf = cfg["sl_buffer_atr"]

    sigL, sigS = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    stopL, stopS = np.full(n, np.nan), np.full(n, np.nan)
    score = np.zeros(n, dtype=int)
    checks = np.empty(n, dtype=object)
    trig = np.array([""] * n, dtype=object)
    zone_txt = np.array([""] * n, dtype=object)

    sh = sl_ = None  # dernier sommet / creux confirmé : [prix, index, déjà cassé ?]
    trend = 0
    zones = []
    for i in range(2 * k, n):
        if np.isnan(atr[i]):
            continue
        p = i - k
        if H[p] == H[p - k:p + k + 1].max():
            sh = [H[p], p, False]
        if L[p] == L[p - k:p + k + 1].min():
            sl_ = [L[p], p, False]

        # cassures de structure → nouveaux order blocks
        for d, piv in ((1, sh), (-1, sl_)):
            if piv is None or piv[2] or not ((C[i] > piv[0]) if d == 1 else (C[i] < piv[0])):
                continue
            piv[2] = True
            choch = trend == -d
            trend = d
            seg = np.arange(piv[1], i + 1)
            m = seg[np.argmin(L[seg])] if d == 1 else seg[np.argmax(H[seg])]
            j = next((jj for jj in range(m, max(m - 6, -1), -1) if (C[jj] < O[jj] if d == 1 else C[jj] > O[jj])), None)
            if j is None:
                continue
            top, bot = H[j], L[j]
            if top - bot > max_h * atr[i] or top - bot <= 0:
                continue
            impulse = (C[i] - bot) if d == 1 else (top - C[i])
            if impulse < min_imp * atr[i]:
                continue
            fvg = any((L[q] > H[q - 2]) if d == 1 else (H[q] < L[q - 2]) for q in range(j + 2, i + 1))
            imp_vol = vol[j + 1:i + 1].mean() if i > j else 0.0
            vol_ok = bool(np.isnan(vol_sma[i]) or vol_sma[i] <= 0 or imp_vol > vol_sma[i])
            zones = [z for z in zones if z["dir"] != d][-2:] + [z for z in zones if z["dir"] == d][-2:]
            zones.append(dict(dir=d, top=top, bot=bot, born=i, j=j, choch=choch, fvg=fvg, vol_ok=vol_ok, touch=None))

        # retour dans les order blocks existants
        keep = []
        for z in zones:
            if z["born"] >= i:
                keep.append(z)
                continue
            d, top, bot = z["dir"], z["top"], z["bot"]
            if i - z["born"] > max_age:
                continue
            if (C[i] < bot) if d == 1 else (C[i] > top):
                continue  # clôture à travers le bloc : annulé
            touched = (L[i] <= top) if d == 1 else (H[i] >= bot)
            if touched and z["touch"] is None:
                z["touch"] = i
            if z["touch"] is not None and i - z["touch"] > confirm:
                continue  # pas de réaction : bloc consommé
            mid = (top + bot) / 2
            reject = (C[i] > O[i] and C[i] >= mid) if d == 1 else (C[i] < O[i] and C[i] <= mid)
            if z["touch"] is not None and reject and not (sigL[i] or sigS[i]):
                if d == 1:
                    leg = H[z["j"]:i].max()
                    retr = (leg - L[i]) / (leg - bot) if leg > bot else 0.0
                else:
                    leg = L[z["j"]:i].min()
                    retr = (H[i] - leg) / (top - leg) if top > leg else 0.0
                htf = bool(c1L[i] if d == 1 else c1S[i])
                ck = [htf, bool(z["fvg"]), bool(retr >= 0.5), bool(z["vol_ok"]), bool(emL[i] if d == 1 else emS[i])]
                sc = int(sum(ck))
                if (htf or not need_htf) and sc >= min_score:
                    if d == 1:
                        sigL[i], stopL[i] = True, bot - buf * atr[i]
                    else:
                        sigS[i], stopS[i] = True, top + buf * atr[i]
                    score[i], checks[i] = sc, ck
                    trig[i] = f"Order block {'CHoCH' if z['choch'] else 'BOS'}"
                    zone_txt[i] = (f"Order block {px(bot)} – {px(top)} (bougie du {hhmm(df.index[z['j']])}), "
                                   f"retour de {retr * 100:.0f} % de l'impulsion"
                                   + (", FVG laissé par l'impulsion" if z["fvg"] else ", sans FVG"))
                    continue  # un seul trade par bloc
            keep.append(z)
        zones = keep

    x["obL"], x["obS"] = sigL, sigS
    x["obStopL"], x["obStopS"] = stopL, stopS
    x["obScore"], x["obChecks"], x["obTrig"], x["obZone"] = score, checks, trig, zone_txt


def add_ict_signals(df, x, cfg):
    """Méthode ICT (Inner Circle Trader), bougie par bougie, sans regarder le futur :
    1. Liquidité : plus haut / plus bas de la veille (PDH/PDL), haut / bas du range Asie (20:00-00:00 New York)
       et derniers sommets / creux confirmés (fractales de `ict_swing` bougies).
    2. Prise de liquidité (sweep) : une mèche dépasse le niveau mais la bougie clôture de l'autre côté.
    3. Changement de structure (MSS) : dans les `ict_mss_bars` bougies qui suivent, une clôture casse le dernier
       creux (sommet) confirmé avant le sweep, avec un déplacement qui laisse un FVG (obligatoire).
    4. Entrée au 1er retour dans ce FVG, sur une bougie qui clôture dans le sens du trade (au plus
       `ict_confirm_bars` bougies après le 1er contact), au plus `ict_max_age` bougies après le MSS. Annulé si une bougie clôture à travers le FVG ou dépasse l'extrême du sweep.
    5. SL derrière l'extrême du sweep (+ `sl_buffer_atr` ATR).
    Points de confluence : killzone (Londres 02:00-05:00 ou New York 07:00-11:00, heure de New York ; obligatoire
    par défaut), liquidité majeure (PDH/PDL/Asie plutôt qu'un simple sommet), zone OTE / premium-discount
    (retour d'au moins 50 % de la jambe de déplacement), tendance UT sup., déplacement fort (≥ `ict_disp_atr` ATR)."""
    n = len(df)
    O, H, L, C = (df[k].to_numpy(dtype=float) for k in ("Open", "High", "Low", "Close"))
    atr = x["atr"].to_numpy(dtype=float)
    c1L, c1S = x["c1L"].to_numpy(dtype=bool), x["c1S"].to_numpy(dtype=bool)
    ny = df.index.tz_convert(NY)
    mins = np.asarray(ny.hour * 60 + ny.minute)
    days = ny_day(df.index)
    k = int(cfg.get("ict_swing", 3))
    mss_bars = int(cfg.get("ict_mss_bars", 20))
    max_age = int(cfg.get("ict_max_age", 30))
    disp_atr = cfg.get("ict_disp_atr", 2.0)
    min_score = int(cfg.get("ict_min_score", 3))
    need_kz = bool(cfg.get("ict_require_killzone", True))
    confirm_bars = int(cfg.get("ict_confirm_bars", 3))
    kzs = [(hm(a), hm(b), nm) for a, b, nm in cfg.get(
        "ict_killzones_ny", [["02:00", "05:00", "Londres"], ["07:00", "11:00", "New York"]])]
    buf = cfg["sl_buffer_atr"]

    def killzone(i):
        return next((nm for a, b, nm in kzs if a <= mins[i] < b), None)

    sigL, sigS = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    stopL, stopS = np.full(n, np.nan), np.full(n, np.nan)
    score = np.zeros(n, dtype=int)
    checks = np.empty(n, dtype=object)
    trig = np.array([""] * n, dtype=object)
    zone_txt = np.array([""] * n, dtype=object)

    # niveaux de liquidité : [prix, nom, majeur ?, déjà pris ?]
    highs, lows = [], []
    swing_hi, swing_lo = [], []          # sommets / creux confirmés : (prix, index)
    cur_day, d_hi, d_lo = None, -np.inf, np.inf
    asia_hi, asia_lo, in_asia = -np.inf, np.inf, False
    sweeps, setups = [], []

    for i in range(2 * k, n):
        # ── nouvelle journée : la veille devient PDH / PDL
        if days[i] != cur_day:
            if cur_day is not None and np.isfinite(d_hi):
                highs = [lv for lv in highs if lv[1] not in ("PDH",)] + [[d_hi, "PDH", True, False]]
                lows = [lv for lv in lows if lv[1] not in ("PDL",)] + [[d_lo, "PDL", True, False]]
            cur_day, d_hi, d_lo = days[i], -np.inf, np.inf
        # ── range Asie (20:00-00:00 New York) : publié à sa clôture
        asia_now = mins[i] >= 20 * 60
        if asia_now:
            if not in_asia:
                asia_hi, asia_lo = -np.inf, np.inf
            asia_hi, asia_lo = max(asia_hi, H[i]), min(asia_lo, L[i])
        elif in_asia and np.isfinite(asia_hi):
            highs = [lv for lv in highs if lv[1] != "haut Asie"] + [[asia_hi, "haut Asie", True, False]]
            lows = [lv for lv in lows if lv[1] != "bas Asie"] + [[asia_lo, "bas Asie", True, False]]
        in_asia = asia_now

        # ── structure : sommets / creux confirmés k bougies plus tard
        p = i - k
        if H[p] == H[p - k:p + k + 1].max():
            swing_hi = (swing_hi + [(H[p], p)])[-6:]
            highs = [lv for lv in highs if lv[2] or not lv[3]][-12:] + [[H[p], "sommet récent", False, False]]
        if L[p] == L[p - k:p + k + 1].min():
            swing_lo = (swing_lo + [(L[p], p)])[-6:]
            lows = [lv for lv in lows if lv[2] or not lv[3]][-12:] + [[L[p], "creux récent", False, False]]

        if np.isnan(atr[i]):
            d_hi, d_lo = max(d_hi, H[i]), min(d_lo, L[i])
            continue

        # ── 1) prise de liquidité : mèche au-delà, clôture en dedans
        for d, levels in ((-1, highs), (1, lows)):
            hit = [lv for lv in levels if not lv[3] and
                   ((H[i] > lv[0] and C[i] < lv[0]) if d == -1 else (L[i] < lv[0] and C[i] > lv[0]))]
            for lv in levels:
                if not lv[3] and ((H[i] > lv[0]) if d == -1 else (L[i] < lv[0])):
                    lv[3] = True  # niveau dépassé : sa liquidité est prise (sweep ou vraie cassure)
            if hit:
                best = max(hit, key=lambda lv: (lv[2], abs(lv[0] - C[i])))
                ref = [sp for sp in (swing_lo if d == -1 else swing_hi) if sp[1] < i]
                if ref:
                    sweeps = [sw for sw in sweeps if sw["dir"] != d] + [dict(
                        dir=d, at=i, ext=H[i] if d == -1 else L[i], name=best[1], major=best[2],
                        mss_level=ref[-1][0])]

        # ── 2) changement de structure (MSS) avec déplacement + FVG
        keep = []
        for sw in sweeps:
            d = sw["dir"]
            if i - sw["at"] > mss_bars:
                continue
            if (H[i] > sw["ext"]) if d == -1 else (L[i] < sw["ext"]):
                continue  # l'extrême du sweep est dépassé : ce n'était pas un sweep
            if i > sw["at"] and ((C[i] < sw["mss_level"]) if d == -1 else (C[i] > sw["mss_level"])):
                fvg = None
                for q in range(i, sw["at"] + 1, -1):
                    if d == -1 and H[q] < L[q - 2]:
                        fvg = (H[q], L[q - 2])
                        break
                    if d == 1 and L[q] > H[q - 2]:
                        fvg = (H[q - 2], L[q])
                        break
                leg_end = L[sw["at"]:i + 1].min() if d == -1 else H[sw["at"]:i + 1].max()
                disp = abs(sw["ext"] - leg_end)
                if fvg is not None:
                    setups = [st for st in setups if st["dir"] != d] + [dict(
                        sw, born=i, bot=fvg[0], top=fvg[1], leg_end=leg_end, strong=disp >= disp_atr * atr[i])]
                continue  # MSS fait (avec ou sans FVG) : ce sweep est consommé
            keep.append(sw)
        sweeps = keep

        # ── 3) entrée au 1er retour dans le FVG
        keep = []
        for st in setups:
            d, bot, top = st["dir"], st["bot"], st["top"]
            if st["born"] >= i:
                keep.append(st)
                continue
            if i - st["born"] > max_age:
                continue
            if (C[i] > top or H[i] > st["ext"]) if d == -1 else (C[i] < bot or L[i] < st["ext"]):
                continue  # FVG traversé ou sweep invalidé
            if d == -1:
                st["leg_end"] = min(st["leg_end"], L[i])
                touched, confirm = H[i] >= bot, C[i] < O[i] and C[i] <= top
                retr = (H[i] - st["leg_end"]) / (st["ext"] - st["leg_end"]) if st["ext"] > st["leg_end"] else 0.0
            else:
                st["leg_end"] = max(st["leg_end"], H[i])
                touched, confirm = L[i] <= top, C[i] > O[i] and C[i] >= bot
                retr = (st["leg_end"] - L[i]) / (st["leg_end"] - st["ext"]) if st["leg_end"] > st["ext"] else 0.0
            if touched and st.get("touch") is None:
                st["touch"] = i
            if st.get("touch") is None:
                keep.append(st)
                continue
            if i - st["touch"] > confirm_bars:
                continue  # pas de réaction après le 1er retour : setup consommé
            if not confirm or sigL[i] or sigS[i]:
                keep.append(st)
                continue
            kz = killzone(i)
            htf = bool(c1L[i] if d == 1 else c1S[i])
            ck = [kz is not None, bool(st["major"]), bool(retr >= 0.5), htf, bool(st["strong"])]
            sc = int(sum(ck))
            if (kz or not need_kz) and sc >= min_score:
                if d == 1:
                    sigL[i], stopL[i] = True, st["ext"] - buf * atr[i]
                else:
                    sigS[i], stopS[i] = True, st["ext"] + buf * atr[i]
                score[i], checks[i] = sc, ck
                trig[i] = f"ICT sweep {st['name']} + MSS + FVG"
                zone_txt[i] = (f"Liquidité prise : {st['name']} {px(st['ext'])} (mèche du "
                               f"{hhmm(df.index[st['at']])}), MSS au {hhmm(df.index[st['born']])}, "
                               f"FVG {px(bot)} – {px(top)}, retour de {retr * 100:.0f} % de la jambe"
                               + (f", killzone {kz}" if kz else ", hors killzone"))
        setups = keep
        d_hi, d_lo = max(d_hi, H[i]), min(d_lo, L[i])

    x["ictL"], x["ictS"] = sigL, sigS
    x["ictStopL"], x["ictStopS"] = stopL, stopS
    x["ictScore"], x["ictChecks"], x["ictTrig"], x["ictZone"] = score, checks, trig, zone_txt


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


ZONE_METHODS = ("ob", "ict")


def simulate(df, x, cfg, method="confluence"):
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
            if method in ZONE_METHODS:
                sig = 1 if row[method + "L"] else (-1 if row[method + "S"] else 0)
            else:
                sig = 1 if row["longSetup"] else (-1 if row["shortSetup"] else 0)
            if sig != 0 and not np.isnan(row["atr"]):
                zone = method in ZONE_METHODS
                if zone:
                    sl = row[method + "StopL"] if sig == 1 else row[method + "StopS"]
                else:
                    sl = row["structL"] if sig == 1 else row["structS"]
                sl = stop_level(C[i], sl, sig, row, cfg, skip_far=zone)
                if sl is None:
                    continue  # bloc trop loin du prix : pas de trade
                risk = abs(C[i] - sl)
                if risk > 0:
                    lng = sig == 1
                    t = dict(
                        dir=sig, entry=C[i], stop=sl, sl0=sl, risk=risk,
                        tp1=C[i] + sig * tp1r * risk, tp2=C[i] + sig * tp2r * risk,
                        tp3=C[i] + sig * tp3r * risk,
                        hit1=False, hit2=False, remaining=1.0, realized=0.0, stop_r=-1.0,
                        score=int(row["scoreL"] if lng else row["scoreS"]),
                        trigger=("Pullback" if (row["pbL"] if lng else row["pbS"])
                                 else "Breakout" if (row["boL"] if lng else row["boS"])
                                 else f"ORB {row['orbName']}"),
                        checks=[bool(row[k + ("L" if lng else "S")]) for k in ("c1", "c2", "c3", "c4")] + [bool(row["c5"])],
                        has_tp3=has_tp3, opened=ts, method=method,
                    )
                    if method in ZONE_METHODS:
                        t.update(score=int(row[method + "Score"]), trigger=row[method + "Trig"],
                                 checks=list(row[method + "Checks"]), detail=row[method + "Zone"])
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


def pxr(p):
    """Prix arrondi au dollar, sans séparateur (format des messages PRÉVISION : 3715)."""
    return f"{p:.0f}"


def usd(d):
    return f"{d:+,.2f} $".replace(",", " ")


def rtxt(r):
    return f"{r:+.2f}R"


def hhmm(ts):
    return ts.tz_convert(PARIS).strftime("%d/%m %H:%M")


METHOD_LABEL = {"confluence": "Confluence Pro", "ob": "Order block (SMC)", "ict": "ICT (liquidité + FVG)", "carnet": "Carnet d'ordre"}
CHECK_LABELS = {
    "confluence": ["Tendance UT sup.", "EMA 50/200", "ADX", "RSI", "Volume"],
    "ob": ["Tendance UT sup.", "FVG dans l'impulsion", "Zone Fibo ≥ 50 %", "Volume de l'impulsion", "EMA 50/200"],
    "ict": ["Killzone", "Liquidité majeure (veille/Asie)", "Zone OTE ≥ 50 %", "Tendance UT sup.", "Déplacement fort"],
    "carnet": ["Mur stable", "Déséquilibre du carnet", "Delta acheteurs/vendeurs", "Mur tenu (absorption)", "Tendance UT sup."],
}
METHOD_HELP = {
    "confluence": "indicateur Confluence Pro : tendance UT supérieure, EMA 50/200, ADX, RSI et volume, déclenché par un pullback, une cassure ou la cassure du range d'ouverture",
    "ob": "Smart Money / order block : une impulsion casse la structure (BOS, ou CHoCH si elle inverse la tendance), "
          "laisse un FVG, puis le prix revient pour la 1re fois dans le dernier bloc opposé avant l'impulsion (l'order block) "
          "et y clôture une bougie de rejet ; SL derrière le bloc",
    "ict": "ICT : le prix prend la liquidité d'un niveau évident (plus haut/bas de la veille, du range Asie ou d'un sommet "
           "récent) par une mèche, puis change de structure (MSS) avec un déplacement qui laisse un FVG ; entrée au 1er "
           "retour dans ce FVG, de préférence pendant une killzone (Londres ou New York) ; SL derrière la mèche du sweep",
    "carnet": "carnet d'ordres réel de Kraken PAXG/USD (or tokenisé) : le prix revient sur un gros mur d'ordres stable "
              "(présent sur plusieurs lectures, pour écarter le spoofing), le carnet penche du même côté et le delta "
              "acheteurs-vendeurs des transactions récentes confirme ; SL derrière le mur",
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
              "EVITER": "🚫 *NON VALIDÉ*"}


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


def format_signal(t, tf, cfg, verdict=None, note="", status=""):
    """Message de trade au format « PRÉVISION » (court), aussi pour les trades non validés (`status` en tête)."""
    sym = cfg.get("symbol_name", "XAUUSD")
    lo, hi = entry_zone(t, cfg)
    st = stars_of(t, verdict)
    st_txt = f"{st:g}".replace(".", ",")
    ps = position_size(t, cfg)
    lines = ([status, ""] if status else []) + [
        f"{'🟢' if t['dir'] == 1 else '🔴'} *PRÉVISION {'BUY' if t['dir'] == 1 else 'SELL'} {sym} (Gold)*",
        "",
        f"Zone d’entrée : {np.floor(lo):.0f} - {np.ceil(hi):.0f}",  # arrondie vers l'extérieur
        "",
        f"🎯 TP1 : {pxr(t['tp1'])}",
        "",
        f"🎯 TP2 : {pxr(t['tp2'])}",
        "",
    ]
    if t.get("has_tp3", True):
        lines += [f"🎯 TP3 : {pxr(t['tp3'])}", ""]
    lines += [
        "🎯 TP4 : Ouvert + Swing",
        "",
        f"✋ SL : {pxr(t['sl0'])}",
        "",
        f"Setup {st_txt} ⭐️",
        "",
        f"_{METHOD_LABEL[method_of(t)]} · {tf} · "
        + (f"{ps['lots']:.2f} lot_" if ps["lots"] >= ps["min_lot"] - 1e-9 else f"< {ps['min_lot']:.2f} lot_"),
    ]
    if verdict:
        lines.append(f"🧠 {verdict.get('resume', '')}")
        if verdict.get("vigilance"):
            lines.append(f"⚠️ {verdict['vigilance']}")
    if note:
        lines.append(note)
    if SPOT["ok"] is False:
        lines.append("⚠️ Prix PAXG non calés sur l'or au comptant : décalage possible avec ton MT5.")
    return "\n".join(lines)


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


# ── calage sur l'or au comptant ──
# PAXG (or tokenisé) cote plusieurs dollars à côté du XAUUSD des courtiers. À chaque passage, on mesure l'écart avec
# une cotation XAU/USD au comptant et on l'ajoute à tous les prix Kraken : mêmes signaux, mais prix à l'échelle de MT5.
SPOT_URL = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD"
SPOT = {"shift": 0.0, "ok": None, "txt": ""}  # ok : None = pas encore mesuré


def spot_bid():
    """Prix BID de l'or au comptant (les bougies MT5 sont tracées sur le BID)."""
    req = urllib.request.Request(SPOT_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        rows = json.loads(resp.read().decode())
    now = time.time()
    bids = [float(p["bid"]) for q in rows if now - q["ts"] / 1000 < 120 for p in q["spreadProfilePrices"]]
    if not bids:
        raise RuntimeError("cotation au comptant trop ancienne")
    return float(np.median(bids))


def paxg_mid():
    q = next(iter(kraken_public("Ticker", {"pair": "PAXGUSD"}).values()))
    return (float(q["a"][0]) + float(q["b"][0])) / 2


def update_spot_shift(state):
    """Mesure l'écart comptant - PAXG ; garde la médiane des mesures des 30 dernières minutes (évite les à-coups).
    Si la cotation manque, reprend le dernier écart connu (72 h max, pour couvrir le week-end)."""
    now = time.time()
    hist = [h for h in state.get("calage", []) if now - h[0] < 72 * 3600]
    err = ""
    try:
        paxg = paxg_mid()
        gap = spot_bid() - paxg
        if abs(gap) > 0.03 * paxg:
            raise RuntimeError(f"écart anormal ({gap:+.2f} $)")
        hist.append([round(now), round(gap, 2)])
    except Exception as e:  # noqa: BLE001
        err = str(e)
    hist = hist[-12:]
    state["calage"] = hist
    if not hist:
        SPOT.update(shift=0.0, ok=False, txt="non calé sur l'or au comptant")
        print(f"Calage : impossible ({err}), prix PAXG bruts")
        return
    recent = [g for t_, g in hist if now - t_ < 30 * 60] or [hist[-1][1]]
    SPOT.update(shift=float(np.median(recent)), ok=True)
    SPOT["txt"] = f"calé sur XAUUSD au comptant {SPOT['shift']:+.2f} $"
    print(f"Calage : {SPOT['shift']:+.2f} $" + (f" (dernier écart connu : {err})" if err else f" · mesure {hist[-1][1]:+.2f} $"))


PRICE_KEYS = ("entry", "stop", "sl0", "tp1", "tp2", "tp3")


def frozen_event(ev, tid, state):
    """Garde dans les messages TP/SL les mêmes prix que dans le signal envoyé, même si l'écart a un peu bougé depuis.
    Un trade envoyé avant le calage reste à l'échelle PAXG de son message."""
    t = ev.get("trade")
    if not t:
        return ev
    d = state.get("calage_trades", {}).get(tid, 0.0) - SPOT["shift"]
    ev = dict(ev, trade={k: (v + d if k in PRICE_KEYS else v) for k, v in t.items()})
    if ev.get("new_stop"):
        ev["new_stop"] = (ev["new_stop"][0] + d, *ev["new_stop"][1:])
    return ev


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
    df = df.astype(float)
    df[["Open", "High", "Low", "Close"]] += SPOT["shift"]
    df.attrs["paxg"] = True
    return df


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


def market_context(df, x, t, tf, news, extra=""):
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
    ]
    if tf in ("1m", "5m"):
        lines.append(f"Tendance 15m : {trend_text(resample_ohlc(df, '15min')['Close'])}")
    lines.append(f"Tendance 1h : {trend_text(resample_ohlc(df, '1h')['Close'], 20, 50)}")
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
            if e["type"] == "exit" and e["trade"]["dir"] == t["dir"] and e["trade"]["opened"] < t["opened"]]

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


def risk_check(t, tf, cfg, state, ts):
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
SYSTEM_PROMPT = """Tu es un trader professionnel spécialisé dans l'or (XAUUSD) en intraday et un gestionnaire de risque exigeant.
Un système automatique (indicateur « Confluence Pro ») propose un trade. Ton rôle : noter ce trade pour décider s'il mérite d'être pris, en t'appuyant sur les principes des grands classiques du trading :
- Tendance et unités de temps multiples (Elder, Triple Screen ; Murphy) : un signal contre la tendance supérieure est plus faible.
- Contexte et action des prix (Al Brooks) : tendance claire ou range ? qualité de la bougie signal ? marché trop étendu loin de sa moyenne ?
- Supports et résistances : un achat juste sous une résistance (plus haut d'hier, sommet récent, chiffre rond, haut du range Asie) ou une vente juste au-dessus d'un support laisse peu de place ; il faut idéalement au moins 1R de champ libre jusqu'au premier obstacle.
- Liquidité : les plus hauts/plus bas évidents attirent souvent des mèches (chasse aux stops) ; un stop placé juste derrière un niveau évident est fragile.
- Volatilité et sessions : l'or bouge surtout à Londres et New York ; la session Asie et la fin de New York donnent plus de faux signaux.
- Annonces économiques : éviter d'entrer dans les 30 minutes avant ou après une annonce USD à fort impact (CPI, NFP, FOMC, PCE…).
- Gestion du risque (Van Tharp, Mark Douglas) : penser en R et en probabilités, être sélectif, ne garder que les configurations au-dessus de la moyenne.

Le signal vient d'une de ces quatre méthodes (indiquée dans le message) ; juge-le selon SA logique :
- Confluence Pro : indicateurs de tendance et de momentum, déclenchés par un pullback, une cassure ou la cassure du range d'ouverture.
- Order block (SMC) : vérifie que la cassure de structure (BOS/CHoCH) est nette, que l'impulsion a laissé un FVG, que le bloc est frais (1er retour), que le prix est en zone discount pour un achat (premium pour une vente) et qu'aucune liquidité évidente (égaux hauts/bas) ne reste à prendre juste derrière le SL.
- ICT : vérifie que la liquidité prise est évidente (plus haut/bas de la veille ou du range Asie de préférence), que la mèche du sweep est franche et rejetée, que le MSS se fait avec un vrai déplacement (grandes bougies) et laisse un FVG net, que l'entrée est en zone premium pour une vente (discount pour un achat) et pendant une killzone, et qu'il reste de la liquidité opposée à viser pour les TP.
- Carnet d'ordre : vérifie que le mur est proche, que le prix le respecte (absorption) et que le delta confirme ; rappelle-toi que les murs peuvent être retirés (spoofing) et que le carnet de PAXG (or tokenisé sur Kraken) est moins profond que le vrai marché de l'or : la structure du graphique doit aller dans le même sens.
Tu reçois le graphique, les niveaux clés avec leur distance en R, les indicateurs, les annonces, les titres de presse récents sur l'or, le résultat de la « Time Machine » (simulation Monte Carlo des prochaines heures et historique des signaux passés) et les 40 dernières bougies.
Les titres de presse sont des pistes, pas des faits : ne t'appuie pas sur un titre seul. La Time Machine est une simulation, pas une prédiction : utilise-la comme un contrôle de réalité (si le SL sort plus souvent que le TP1, sois plus exigeant).
Donne une NOTE de 1 à 10 à la QUALITÉ DU TRADE proposé (pas à ta certitude) : un mauvais trade dont tu es sûr qu'il est mauvais a une note basse.
- 10 : configuration exceptionnelle, tout est aligné (tendance, niveau, déclencheur, volume, session), champ libre d'au moins 2R, aucune objection.
- 9 : très bon trade, à prendre ; au plus une réserve mineure.
- 8 : presque valide ; bon trade, mais il manque une confirmation nette.
- 7 : risqué ; idée défendable, mais un vrai défaut (obstacle proche, contre-tendance, range, volume absent…).
- 5-6 : médiocre. 1-4 : mauvais.
Les notes 9 et 10 sont marquées « à prendre » et engagent de l'argent réel : elles doivent rester rares et se mériter. Ne gonfle jamais une note ; dans le doute, mets la plus basse. Ne modifie pas l'entrée, le SL ni les TP.
Réponds UNIQUEMENT avec un objet JSON valide, en français, sans texte autour :
{"note": entier de 1 à 10, "resume": "une phrase courte (20 mots max)", "raisons": ["raison 1", "raison 2", "raison 3"], "vigilance": "le principal point à surveiller, en quelques mots"}"""


def ask_claude(png, context, t, tf, cfg):
    key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
    if not key:
        return None, "clé ANTHROPIC_API_KEY absente"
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
    if png:
        import base64

        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                     "data": base64.b64encode(png).decode()}})
    content.append({"type": "text", "text": trade_txt})
    body = json.dumps({
        "model": cfg.get("ai_model", "claude-sonnet-5-5"),
        "max_tokens": 1500,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": content}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
    )
    last_err = None
    for attempt in range(2):  # 1 nouvel essai si la réponse est vide/coupée
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                raw = r.read().decode(errors="ignore")
            if not raw.strip():
                last_err = "API Claude : réponse vide du serveur"
                continue
            try:
                resp = json.loads(raw)
            except ValueError:
                last_err = f"API Claude : réponse non JSON du serveur : {raw[:200]}"
                continue
            text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text").strip()
            stop = resp.get("stop_reason")
            if text.startswith("```"):
                text = text.strip("`")
                if text.lower().startswith("json"):
                    text = text[4:]
            i, j = text.find("{"), text.rfind("}")
            if i == -1 or j <= i:
                last_err = (f"API Claude : pas de JSON dans la réponse (stop={stop}) : "
                            f"{text[:200] or 'texte vide'}")
                continue
            verdict = json.loads(text[i: j + 1])
            note = int(round(float(verdict.get("note") or 0)))
            if not 1 <= note <= 10:
                last_err = f"API Claude : note absente ou invalide ({verdict.get('note')})"
                continue
            verdict["note"] = note
            verdict["decision"] = tier_of(note, cfg)  # la décision vient toujours de la note
            return verdict, None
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

    # stop journalier : seulement sur les trades réellement envoyés
    if cfg.get("daily_stop", True):
        day = ny_day(pd.DatetimeIndex([last]))[0]
        day_r = sum(j["r"] for j in state["journal"] if j.get("ok", True) and j["tf"] == tf
                    and j.get("method", "confluence") == method_of(t)
                    and ny_day(pd.DatetimeIndex([pd.Timestamp(j["t"])]))[0] == day)
        if day_r <= -cfg.get("daily_stop_r", 3.0):
            print(f"{tf} : signal ignoré, stop journalier atteint ({day_r:+.2f}R)")
            return "STOP"

    news, block = news_around(last)
    if cfg.get("news_filter", True) and block and abs(block[1]) <= cfg.get("news_block_minutes", 30):
        print(f"{tf} : signal bloqué par l'annonce « {block[0]} »")
        if cfg.get("send_rejected", False):
            send(format_signal(t, tf, cfg, status=f"🚫 *NON VALIDÉ* · annonce USD à fort impact « {block[0]} » toute proche"))
        return "NEWS"

    # Risk Manager : un trade qui dépasse tes limites n'est jamais envoyé
    passed, risk_txt = risk_check(t, tf, cfg, state, last)
    if not passed:
        print(f"{tf} : signal bloqué par le contrôle du risque\n{risk_txt.replace('*', '')}")
        if cfg.get("send_rejected", False):
            send(format_signal(t, tf, cfg, status=f"🚫 *NON VALIDÉ* · contrôle du risque : {risk_txt}"))
        return "RISQUE"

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
                if cfg.get("send_rejected", False):
                    send(format_signal(t, tf, cfg, status=f"🚫 *NON VALIDÉ* · Time Machine : TP1 avant SL "
                                                          f"{mc['tp1'] * 100:.0f} % seulement"))
                return "TM"
        except Exception as e:  # noqa: BLE001
            print(f"{tf} : Time Machine impossible ({e})")
    base_msg = format_signal(t, tf, cfg)

    png = chart_png(df, x, t, tf, cfg)
    if not cfg.get("ai_review", True):
        send_photo(png, f"Signal {sig_name(t, tf)}")
        send(base_msg)
        return "SANS_IA"

    verdict, err = ask_claude(png, market_context(df, x, t, tf, news, tm_txt), t, tf, cfg)
    if verdict is None:
        print(f"{tf} : {err}")
        if cfg.get("if_ai_fails", "send") == "send":
            send_photo(png, f"Signal {sig_name(t, tf)}")
            send(format_signal(t, tf, cfg, note="⚠️ Analyse Claude indisponible : vérifie le graphique toi-même."))
            return "SANS_IA"
        return "ERREUR_IA"

    dec, note = verdict["decision"], verdict["note"]
    state.setdefault("notes", {})[tid_of(tf, method_of(t), t["opened"])] = note
    print(f"{tf} : Claude → {dec} {note}/10 · {verdict.get('resume', '')}")
    if dec == "PRENDRE":
        send_photo(png, f"{sig_name(t, tf)} · note {note}/10")
    if dec != "EVITER" or cfg.get("send_rejected", False):
        send(format_signal(t, tf, cfg, verdict, status=f"{TIER_LABEL[dec]} · Claude {note}/10"))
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
        names = {"PRESQUE": "presque valides 8/10", "RISQUE_IA": "risqués 7/10", "EVITER": "non validés par Claude", "NEWS": "annonces", "RISQUE": "contrôle du risque", "TM": "Time Machine"}
        detail = ", ".join(f"{names.get(k, k)} {v} ({sum(j['r'] for j in rejected if j.get('dec') == k):+.2f}R)"
                           for k, v in why.items())
        lines.append(f"\n🚫 Signaux écartés ({detail}) : {len(rejected)} → auraient fait *{rr:+.2f}R*\n{verdict}")
    return "\n".join(lines)


def maybe_weekly_report(state, cfg, force=False):
    now = pd.Timestamp.now(tz="UTC")
    ny = now.tz_convert(NY)
    after_close = (ny.day_of_week == 4 and ny.hour >= 17) or ny.day_of_week == 5 or (ny.day_of_week == 6 and ny.hour < 18)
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
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1)


SENT_DECISIONS = ("PRENDRE", "SANS_IA")
FILTERED_DECISIONS = ("PRESQUE", "RISQUE_IA", "EVITER", "NEWS", "RISQUE", "TM")
ACTION_DECISIONS = SENT_DECISIONS + ("PRESQUE", "RISQUE_IA")  # trades que tu peux avoir pris


def followed(dec, cfg):
    """Vrai si le trade a été reçu sur Telegram : on envoie alors aussi ses TP et son SL."""
    return dec in ACTION_DECISIONS or (dec in FILTERED_DECISIONS and cfg.get("send_rejected", False))


def followup(ev, tid, dec, tf, cfg, source, state):
    """Message TP/SL avec le niveau du trade ; pour un trade non validé, c'est un suivi « pour info »."""
    if dec not in ACTION_DECISIONS:
        ev = dict(ev, new_stop=None)  # pas de consigne de SL sur un trade qu'on déconseille
    msg = format_event(ev, tf, cfg, source)
    if dec in ("PRENDRE", "SANS_IA"):
        return msg
    note = state.get("notes", {}).get(tid)
    head = TIER_LABEL.get(dec, TIER_LABEL["EVITER"]) + (f" · Claude {note}/10" if note else "")
    if dec in ("NEWS", "RISQUE", "TM"):
        head += {"NEWS": " · annonce", "RISQUE": " · contrôle du risque", "TM": " · Time Machine"}[dec]
    msg = f"{head} · suivi\n{msg}"
    if ev["type"] == "exit":
        rr = ev["trade"]["realized"]
        msg += "\n" + ("👍 Ce trade était gagnant" if rr > 1e-4 else "👎 Ce trade était perdant" if rr < -1e-4
                       else "➖ Ce trade finit à zéro")
    return msg


def journal_exit(state, cfg, e, tf, method, dec):
    """Enregistre la sortie d'un trade (envoyé ou écarté) et prévient si le stop journalier est atteint."""
    tr = e["trade"]
    if dec in SENT_DECISIONS or dec in FILTERED_DECISIONS:
        state["journal"].append(
            dict(t=e["time"].isoformat(), week=week_id(e["time"]), tf=tf, dir=tr["dir"], method=method,
                 r=round(tr["realized"], 4), kind=e["kind"], ok=dec in SENT_DECISIONS, dec=dec)
        )
    if dec in SENT_DECISIONS and cfg.get("daily_stop", True):
        day = ny_day(pd.DatetimeIndex([e["time"]]))[0]
        day_r = sum(j["r"] for j in state["journal"] if j.get("ok", True) and j["tf"] == tf
                    and j.get("method", "confluence") == method
                    and ny_day(pd.DatetimeIndex([pd.Timestamp(j["t"])]))[0] == day)
        if day_r <= -cfg.get("daily_stop_r", 3.0) and day_r - tr["realized"] > -cfg.get("daily_stop_r", 3.0):
            send(f"⛔ XAUUSD {tf} · {METHOD_LABEL[method]} : stop journalier atteint ({day_r:+.2f}R). "
                 "Plus de signaux aujourd'hui pour cette méthode sur cette unité de temps.")


def process_events(df, x, tf, method, events, open_trade, cfg, source, state):
    key = tf if method == "confluence" else f"{tf}|{method}"
    last_bar = df.index[-1]
    prev = state["last"].get(key)
    label = METHOD_LABEL[method]
    if prev is None:
        if method == "confluence" and open_trade is not None:  # premier passage : trade en cours signalé sans analyse
            tid = tid_of(tf, method, open_trade["opened"])
            state["decisions"][tid] = "SANS_IA"
            state.setdefault("calage_trades", {})[tid] = SPOT["shift"]
            ev = dict(time=open_trade["opened"], type="entry", trade=open_trade)
            send("(trade déjà en cours au démarrage, non analysé)\n" + format_signal(open_trade, tf, cfg))
        # nouvelle méthode : on commence à surveiller à partir de maintenant, sans renvoyer le passé
    else:
        for e in [e for e in events if e["time"] > pd.Timestamp(prev)][-10:]:
            tr = e.get("trade", {})
            tid = tid_of(tf, method, tr["opened"]) if tr else None
            if e["type"] == "entry":
                late = not (open_trade and tr["opened"] == open_trade["opened"])
                if late:
                    state["decisions"][tid] = "TROP_TARD"
                    print(f"{tf} {label} : signal du {hhmm(e['time'])} déjà terminé, non envoyé")
                else:
                    state.setdefault("calage_trades", {})[tid] = SPOT["shift"]
                    state["decisions"][tid] = review_signal(df, x, open_trade, tf, cfg, source, state, events)
            elif e["type"] == "exit":
                dec = state["decisions"].get(tid)
                if followed(dec, cfg):
                    send(followup(frozen_event(e, tid, state), tid, dec, tf, cfg, source, state))
                journal_exit(state, cfg, e, tf, method, dec)
            elif e["type"] in ("tp1", "tp2"):
                dec = state["decisions"].get(tid)
                if followed(dec, cfg):
                    send(followup(frozen_event(e, tid, state), tid, dec, tf, cfg, source, state))
    if open_trade is not None:
        friday_warning(open_trade, tf, cfg, state)
    state["last"][key] = last_bar.isoformat()
    print(f"{tf} {label} : ok · dernière bougie {hhmm(last_bar)} · {source}"
          + (f" · trade en cours ({'ACHAT' if open_trade['dir'] == 1 else 'VENTE'})" if open_trade else ""))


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


# ───────────────────────────── méthode « Carnet d'ordre » (Kraken PAXG/USD, en direct) ─────────────────────────────
def kraken_public(endpoint, params):
    url = f"https://api.kraken.com/0/public/{endpoint}?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=20) as r:
        data = json.loads(r.read().decode())
    if data.get("error"):
        raise RuntimeError(f"Kraken {endpoint} : {data['error']}")
    return data["result"]


def book_snapshot():
    res = kraken_public("Depth", {"pair": "PAXGUSD", "count": 500})
    book = next(v for k, v in res.items() if k != "last")
    bids = [(float(p) + SPOT["shift"], float(v)) for p, v, *_ in book["bids"]]
    asks = [(float(p) + SPOT["shift"], float(v)) for p, v, *_ in book["asks"]]
    return bids, asks


def recent_trades(minutes=20):
    res = kraken_public("Trades", {"pair": "PAXGUSD", "since": int(time.time() - minutes * 60)})
    rows = next(v for k, v in res.items() if k != "last")
    return [(float(r[0]) + SPOT["shift"], float(r[1]), float(r[2]), r[3]) for r in rows]  # prix, volume, heure, b/s


def read_book(cfg, atr):
    """Lit le carnet `carnet_snapshots` fois (espacées de `carnet_snapshot_gap` s) : seuls les murs présents à
    chaque lecture comptent (un mur qui apparaît et disparaît est souvent du spoofing)."""
    n_snap = int(cfg.get("carnet_snapshots", 3))
    gap = float(cfg.get("carnet_snapshot_gap", 10))
    bucket = max(0.5, cfg.get("carnet_bucket_atr", 0.25) * atr)
    band = cfg.get("carnet_band_atr", 2.0) * atr
    mult = cfg.get("carnet_wall_mult", 3.0)
    snaps = []
    for k in range(n_snap):
        if k:
            time.sleep(gap)
        bids, asks = book_snapshot()
        if not bids or not asks:
            raise RuntimeError("carnet vide")
        mid = (bids[0][0] + asks[0][0]) / 2
        bb, ab = {}, {}
        for p_, v in bids:
            if p_ >= mid - band:
                bb[int(np.floor(p_ / bucket))] = bb.get(int(np.floor(p_ / bucket)), 0.0) + v
        for p_, v in asks:
            if p_ <= mid + band:
                ab[int(np.floor(p_ / bucket))] = ab.get(int(np.floor(p_ / bucket)), 0.0) + v
        bv, av = sum(bb.values()), sum(ab.values())
        med = float(np.median(list(bb.values()) + list(ab.values()))) if (bb or ab) else 0.0
        snaps.append(dict(mid=mid, spread=asks[0][0] - bids[0][0], bid=bb, ask=ab,
                          imb=(bv - av) / (bv + av) if bv + av > 0 else 0.0, bv=bv, av=av, med=med))

    def stable(side):
        keys = None
        for sn in snaps:
            big = {k for k, v in sn[side].items() if sn["med"] > 0 and v >= mult * sn["med"]}
            keys = big if keys is None else keys & big
        out = []
        for k in sorted(keys or []):
            v = min(sn[side].get(k, 0.0) for sn in snaps)
            ratio = min(sn[side].get(k, 0.0) / sn["med"] for sn in snaps if sn["med"] > 0)
            out.append(dict(lo=k * bucket, hi=(k + 1) * bucket, vol=v, ratio=ratio))
        return out

    return dict(mid=snaps[-1]["mid"], spread=snaps[-1]["spread"], imb=float(np.mean([sn["imb"] for sn in snaps])),
                bv=snaps[-1]["bv"], av=snaps[-1]["av"], bid_walls=stable("bid"), ask_walls=stable("ask"),
                bucket=bucket, band=band, n=n_snap)


def carnet_signal(df, x, cfg, book, trades):
    """Achat : le prix touche un mur acheteur stable et le tient (absorption), le carnet penche côté acheteurs et le
    delta des transactions récentes est positif. Vente : l'inverse. SL derrière le mur, TP à 1R/2R/3R.
    Retourne (trade ou None, résumé lisible du carnet)."""
    atr = float(x["atr"].iloc[-1])
    H, L, C = df["High"].values, df["Low"].values, df["Close"].values
    now = time.time()
    price = trades[-1][0] if trades else book["mid"]
    d15 = sum(v if sd == "b" else -v for _, v, ts, sd in trades if ts >= now - 15 * 60)
    d5 = sum(v if sd == "b" else -v for _, v, ts, sd in trades if ts >= now - 5 * 60)
    vol15 = sum(v for _, v, ts, _ in trades if ts >= now - 15 * 60)
    min_imb = cfg.get("carnet_min_imbalance", 0.2)
    reach = cfg.get("carnet_wall_distance_atr", 1.0) * atr
    summary = (f"Carnet Kraken PAXG/USD ({book['n']} lectures) : déséquilibre {book['imb'] * 100:+.0f} % "
               f"(acheteurs {book['bv']:.1f} oz / vendeurs {book['av']:.1f} oz à ±{book['band']:.2f} $) · "
               f"delta 15 min {d15:+.2f} oz sur {vol15:.2f} oz échangées · spread {book['spread']:.2f} $")
    walls_b = [w for w in book["bid_walls"] if w["hi"] <= price + book["bucket"] and price - w["hi"] <= reach]
    walls_a = [w for w in book["ask_walls"] if w["lo"] >= price - book["bucket"] and w["lo"] - price <= reach]
    near_b = sorted(book["bid_walls"], key=lambda w_: -w_["hi"])[:3]
    near_a = sorted(book["ask_walls"], key=lambda w_: w_["lo"])[:3]
    summary += (" · murs acheteurs : " + (", ".join(f"{px(w['lo'])} ({w['ratio']:.1f}×)" for w in near_b) or "aucun")
                + " · murs vendeurs : " + (", ".join(f"{px(w['lo'])} ({w['ratio']:.1f}×)" for w in near_a) or "aucun"))
    cands = []
    if walls_b and cfg["direction"] in ("both", "long"):
        w = max(walls_b, key=lambda w_: w_["hi"])  # le plus proche sous le prix
        touched = L[-3:].min() <= w["hi"] + 0.25 * atr
        held = L[-1] >= w["lo"] - 0.15 * atr and C[-1] > w["lo"]
        ck = [True, book["imb"] >= min_imb, d15 > 0 and d5 >= 0, bool(touched and held), bool(x["c1L"].iloc[-1])]
        if touched and held and ck[1] and ck[2]:
            cands.append((1, w, ck))
    if walls_a and cfg["direction"] in ("both", "short"):
        w = min(walls_a, key=lambda w_: w_["lo"])
        touched = H[-3:].max() >= w["lo"] - 0.25 * atr
        held = H[-1] <= w["hi"] + 0.15 * atr and C[-1] < w["hi"]
        ck = [True, book["imb"] <= -min_imb, d15 < 0 and d5 <= 0, bool(touched and held), bool(x["c1S"].iloc[-1])]
        if touched and held and ck[1] and ck[2]:
            cands.append((-1, w, ck))
    if len(cands) != 1:
        return None, summary
    d, w, ck = cands[0]
    if sum(ck) < cfg.get("carnet_min_score", 4):
        return None, summary
    sl = w["lo"] - 0.3 * atr if d == 1 else w["hi"] + 0.3 * atr
    sl = stop_level(price, sl, d, x.iloc[-1], cfg, skip_far=True)
    if sl is None:
        return None, summary
    risk = abs(price - sl)
    p1f = cfg["tp1_percent"] / 100.0
    p2f = min(cfg["tp2_percent"], 100 - cfg["tp1_percent"]) / 100.0
    t = dict(dir=d, entry=price, stop=sl, sl0=sl, risk=risk,
             tp1=price + d * cfg["tp1_r"] * risk, tp2=price + d * cfg["tp2_r"] * risk, tp3=price + d * cfg["tp3_r"] * risk,
             hit1=False, hit2=False, remaining=1.0, realized=0.0, stop_r=-1.0, has_tp3=max(0.0, 1 - p1f - p2f) > 1e-4,
             opened=df.index[-1], method="carnet", score=int(sum(ck)), checks=ck,
             trigger=f"Mur {'acheteur' if d == 1 else 'vendeur'} à {px(w['lo'])}–{px(w['hi'])} ({w['ratio']:.1f}× la taille moyenne)",
             detail=summary)
    return t, summary


def _trade_to_json(t):
    return {k: (v.isoformat() if isinstance(v, pd.Timestamp) else v) for k, v in t.items()}


def _trade_from_json(t):
    t = dict(t)
    t["opened"] = pd.Timestamp(t["opened"])
    return t


def run_carnet(cfg, state):
    """Suit le trade carnet en cours (TP/SL sur les bougies 5m), puis cherche un nouveau signal."""
    tf = "5m"
    st = state.setdefault("carnet", {"open": None, "checked": None, "last_signal": None})
    raw = fetch_kraken(tf)
    source = "Kraken PAXG/USD (carnet + transactions, temps réel)"
    df = prepare(raw, tf)
    if len(df) < 60:
        print(f"Carnet d'ordre : pas assez de bougies 5m ({len(df)})")
        return
    x = compute(df, cfg, HTF[tf])

    # 1) trade en cours
    if st.get("open"):
        t = _trade_from_json(st["open"])
        tid = tid_of(tf, "carnet", t["opened"])
        dec = state["decisions"].get(tid)
        since = pd.Timestamp(st.get("checked") or t["opened"])
        for ts, row in df[df.index > since].iterrows():
            evs, closed = manage_bar(t, row["High"], row["Low"], ts, cfg)
            for e in evs:
                if e["type"] in ("tp1", "tp2", "exit") and followed(dec, cfg):
                    send(followup(e, tid, dec, tf, cfg, source, state))
                if e["type"] == "exit":
                    journal_exit(state, cfg, e, tf, "carnet", dec)
            st["checked"] = ts.isoformat()
            if closed:
                t = None
                break
        st["open"] = _trade_to_json(t) if t is not None else None
        if t is not None:
            friday_warning(t, tf, cfg, state)
            print("Carnet d'ordre : trade en cours, pas de nouveau signal")
            return

    # 2) nouveau signal (marché ouvert, un trade à la fois, pas deux fois sur la même bougie)
    now = pd.Timestamp.now(tz="UTC")
    if not spot_open_mask(pd.DatetimeIndex([now]))[0]:
        print("Carnet d'ordre : marché fermé")
        return
    if st.get("last_signal") and pd.Timestamp(st["last_signal"]) >= df.index[-1] - pd.Timedelta(
            minutes=cfg.get("carnet_cooldown_minutes", 30)):
        print("Carnet d'ordre : pause après le dernier signal")
        return
    book = read_book(cfg, float(x["atr"].iloc[-1]))
    trades = recent_trades(20)
    t, summary = carnet_signal(df, x, cfg, book, trades)
    print("Carnet d'ordre : " + summary)
    if t is None:
        return
    tid = tid_of(tf, "carnet", t["opened"])
    st["last_signal"] = t["opened"].isoformat()
    dec = review_signal(df, x, t, tf, cfg, source, state, ())
    state["decisions"][tid] = dec
    if dec in SENT_DECISIONS or dec in FILTERED_DECISIONS:
        st["open"], st["checked"] = _trade_to_json(t), t["opened"].isoformat()
BOT_VERSION = "2.6-sl-larges"


def run_once(cfg, state):
    update_spot_shift(state)
    if not state["last"]:
        ia = "avec analyse Claude avant chaque signal" if cfg.get("ai_review", True) else "sans analyse Claude"
        send(
            f"🤖 Bot {cfg.get('symbol_name', 'XAUUSD')} démarré — unités de temps : {', '.join(cfg['timeframes'])}, {ia}.\n"
            "Tu recevras les signaux validés, chaque TP/SL touché et le bilan du vendredi soir."
        )
    elif state.get("version") != BOT_VERSION:
        send(
            "🆕 *Bot XAUUSD mis à jour*\n"
            "• SL plus larges : calculés sur l'amplitude du vrai XAUUSD, et plus sur celle de PAXG (plus faible)\n"
            "• SL minimum : 2,5 ATR en 5m et 2 ATR en 15m, pour toutes les méthodes\n"
            "• TP1, TP2 et TP3 s'éloignent en proportion (1R / 2R / 3R) et la taille baisse : même risque en $\n"
        )
    state["version"] = BOT_VERSION
    sim_cfg = dict(cfg, daily_stop=False)  # le stop journalier est géré sur les trades réellement envoyés
    methods = (["confluence"] + (["ob"] if cfg.get("ob_enabled", True) else [])
               + (["ict"] if cfg.get("ict_enabled", True) else []))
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
        except Exception as e:  # noqa: BLE001
            print(f"{tf} : ignoré ({e})")
            continue
        for method in methods:
            try:
                events, open_trade = simulate(df, x, sim_cfg, method)
                process_events(df, x, tf, method, events, open_trade, cfg, source, state)
            except Exception as e:  # noqa: BLE001
                print(f"{tf} {METHOD_LABEL[method]} : erreur ({e})")
    if cfg.get("carnet_enabled", True):
        try:
            run_carnet(cfg, state)
        except Exception as e:  # noqa: BLE001
            print(f"Carnet d'ordre : erreur ({e})")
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

    send("🧪 *Test lancé* : je vérifie toutes les fonctionnalités, réponse complète dans un instant…")
    item(True, "Telegram", "le bot peut t'écrire et lire tes commandes")
    update_spot_shift(state if state is not None else {})
    item(True if SPOT["ok"] else None, "Calage des prix", SPOT["txt"])

    tf = cfg["timeframes"][-1]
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

    t = None
    if df is not None and len(df) >= cfg["ema_slow"] + 50:
        try:
            x = compute(df, cfg, HTF[tf])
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
            t = dict(dir=d, entry=e, stop=sl, sl0=sl, risk=risk, tp1=e + d * cfg["tp1_r"] * risk,
                     tp2=e + d * cfg["tp2_r"] * risk, tp3=e + d * cfg["tp3_r"] * risk, hit1=False, hit2=False,
                     remaining=1.0, realized=0.0, stop_r=-1.0, has_tp3=p3 > 1e-4, opened=last, trigger="Pullback",
                     score=int(row["scoreL"] if d == 1 else row["scoreS"]),
                     checks=[bool(row[k + ("L" if d == 1 else "S")]) for k in ("c1", "c2", "c3", "c4")] + [bool(row["c5"])])
        except Exception as e:  # noqa: BLE001
            item(False, "Indicateur Confluence Pro", str(e)[:150])
        if x is not None and cfg.get("ob_enabled", True):
            try:
                ev_ob, open_ob = simulate(df, x, dict(cfg, daily_stop=False), "ob")
                ent = [e_["trade"] for e_ in ev_ob if e_["type"] == "exit"]
                wins = sum(1 for p_ in ent if p_["hit1"])
                item(True, f"Order block (SMC) {tf}",
                     f"{sum(1 for e_ in ev_ob if e_['type'] == 'entry')} signaux sur l'historique · TP1 atteint {wins}/{len(ent)}"
                     + (f" · moyenne {np.mean([p_['realized'] for p_ in ent]):+.2f}R" if ent else "")
                     + (f" · trade en cours ({'ACHAT' if open_ob['dir'] == 1 else 'VENTE'})" if open_ob else ""))
            except Exception as e:  # noqa: BLE001
                item(False, "Order block (SMC)", str(e)[:150])
        if x is not None and cfg.get("ict_enabled", True):
            try:
                ev_i, open_i = simulate(df, x, dict(cfg, daily_stop=False), "ict")
                ent = [e_["trade"] for e_ in ev_i if e_["type"] == "exit"]
                wins = sum(1 for p_ in ent if p_["hit1"])
                item(True, f"ICT {tf}",
                     f"{sum(1 for e_ in ev_i if e_['type'] == 'entry')} signaux sur l'historique · TP1 atteint {wins}/{len(ent)}"
                     + (f" · moyenne {np.mean([p_['realized'] for p_ in ent]):+.2f}R" if ent else "")
                     + (f" · trade en cours ({'ACHAT' if open_i['dir'] == 1 else 'VENTE'})" if open_i else ""))
            except Exception as e:  # noqa: BLE001
                item(False, "ICT", str(e)[:150])
    elif df is not None:
        item(False, "Indicateur Confluence Pro", f"pas assez de bougies ({len(df)})")

    if cfg.get("carnet_enabled", True):
        try:
            d5 = prepare(fetch_kraken("5m"), "5m")
            x5 = compute(d5, cfg, HTF["5m"])
            book = read_book(dict(cfg, carnet_snapshots=2, carnet_snapshot_gap=3), float(x5["atr"].iloc[-1]))
            sig_c, summ = carnet_signal(d5, x5, cfg, book, recent_trades(20))
            item(True, "Carnet d'ordre (Kraken PAXG/USD)", summ + (" · signal possible maintenant" if sig_c else " · pas de signal maintenant"))
        except Exception as e:  # noqa: BLE001
            item(False, "Carnet d'ordre", str(e)[:150])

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
        verdict, err = ask_claude(png, market_context(df, x, t, tf, news, tm_txt), t, tf, cfg)
        if verdict is None:
            item(False, "Claude", err[:200])
        else:
            item(True, f"Claude ({cfg.get('ai_model', 'claude-sonnet-5-5')})",
                 f"a analysé le faux signal : {verdict['decision']} {verdict['note']}/10")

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
        send("🧪 *FAUX signal de test sur les prix actuels : ne pas trader*\n\n" + format_signal(t, tf, cfg, verdict))


# ───────────────────────────── commandes Telegram (/test, /aide) ─────────────────────────────
HELP = ("🤖 *Commandes du bot XAUUSD*\n"
        "/test : vérifie toutes les fonctionnalités (prix, 3 méthodes, Time Machine, risque, annonces, Claude)\n"
        "/bilan : bilan de la semaine en cours\n"
        "/aide : cette liste\n"
        "🏢 *MyComp* : écris n'importe quelle tâche (sans /) et les équipes RH, Finance, R&D, Trading, "
        "Risques, Technique et Communication travaillent ensemble pour te répondre.\n"
        "Le bot se lance toutes les 5 minutes : la réponse arrive dans les 5 minutes.")


def check_commands(cfg, state):
    """Lit les messages envoyés au bot depuis le dernier passage et répond aux commandes de TON chat uniquement."""
    token = (os.getenv("TELEGRAM_TOKEN") or "").strip()
    chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not (token and chat):
        return
    try:
        q = urllib.parse.urlencode({"offset": state.get("tg_offset", 0), "timeout": 0,
                                    "allowed_updates": json.dumps(["message"])})
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates?{q}", timeout=30) as r:
            updates = json.loads(r.read().decode()).get("result", [])
    except Exception as e:  # noqa: BLE001
        print(f"Telegram : lecture des commandes impossible ({e})")
        return
    now = time.time()
    todo = []
    taches = []
    for u in updates:
        state["tg_offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) != chat:
            continue  # seulement toi : les autres chats sont ignorés
        if now - m.get("date", 0) > 30 * 60:
            continue  # message trop ancien : on ne rejoue pas de vieilles commandes
        raw = (m.get("text") or "").strip()
        cmd = raw.lower().split("@")[0]
        if cmd in ("/test", "test"):
            todo.append("test")
        elif cmd in ("/bilan", "bilan"):
            todo.append("bilan")
        elif cmd in ("/aide", "aide", "/help", "/start"):
            todo.append("aide")
        elif raw and not raw.startswith("/"):
            taches.append(raw)  # tout autre message = une tâche pour la société MyComp
    for c in dict.fromkeys(todo):  # une seule fois chaque commande
        print(f"Commande Telegram : /{c}")
        if c == "test":
            run_test(cfg, state)
        elif c == "bilan":
            maybe_weekly_report(state, cfg, force=True)
        else:
            send(HELP)
    if taches:
        save_state(state)  # offset enregistré avant le travail : une tâche n'est jamais traitée deux fois
        import societe

        for tache in taches[:3]:
            print("Société : nouvelle tâche reçue")  # le texte n'est jamais écrit dans les journaux (dépôt public)
            societe.handle(tache, cfg, send)


def main():
    args = set(sys.argv[1:])
    state = load_state()
    if "--test" in args:
        run_test(json.load(open(CONFIG_FILE)), state)
        return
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
