"""Règles des stratégies mécaniques du bot (or et Nasdaq).

Ce fichier ne passe aucun ordre et n'appelle aucun service : il transforme des bougies en décisions.
Le bot ET le backtest utilisent exactement ces fonctions, pour que le test corresponde au direct.

Données attendues (`B`) : dictionnaire {"M5": df, "M15": df, "M30": df, "H1": df, "H4": df, "D1": df}
  - colonnes Open, High, Low, Close, Volume ; index = heure d'ouverture de la bougie, heure serveur MT5 (New York + 7 h, sans fuseau) ;
  - bougies TERMINÉES seulement, sauf D1 où la journée en cours peut être présente (seule son ouverture est utilisée).

`table(code, B)` renvoie une ligne par moment de décision (clôture d'une bougie) :
  sig : 1 achat, -1 vente, 0 rien
  sl  : prix du stop si > 0, sinon distance depuis l'entrée (en négatif)
  tp  : même convention, NaN = pas de TP
  xl, xs : sortie d'un achat / d'une vente
  tr  : nouveau niveau du stop suiveur (NaN = ne pas bouger)
"""
import numpy as np
import pandas as pd

DUREE = {"M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}

# code : marché, nom, bougie de décision, sortie forcée (minutes, heure serveur ; None = peut passer la nuit), entrées max par sens et par jour
CATALOGUE = {
    # ── Or ──
    "BK": dict(marche="or", nom="Range Balke", tf="M5", fin=18 * 60 + 55, maxi=1),
    "DO": dict(marche="or", nom="Dual Thrust", tf="M5", fin=23 * 60 + 45, maxi=1),
    "HB": dict(marche="or", nom="Haut/bas de la veille", tf="M30", fin=23 * 60 + 45, maxi=1),
    "N7": dict(marche="or", nom="NR7 journalier", tf="M30", fin=23 * 60 + 45, maxi=1),
    "GN": dict(marche="or", nom="Range New York + sens du jour", tf="M5", fin=23 * 60, maxi=1),
    "EM": dict(marche="or", nom="Croisement EMA 20/50", tf="H1", fin=None, maxi=5),
    "M2": dict(marche="or", nom="Moyenne 200 (achat seul)", tf="H1", fin=None, maxi=5),
    "ZO": dict(marche="or", nom="Zone de bruit", tf="H1", fin=22 * 60 + 55, maxi=5),
    "RE": dict(marche="or", nom="Repli sur EMA 20", tf="H4", fin=None, maxi=5),
    "S4": dict(marche="or", nom="Supertrend 4h", tf="H4", fin=None, maxi=5),
    # ── Nasdaq ──
    "RP": dict(marche="nas", nom="Achat sur repli", tf="M5", fin=None, maxi=1),
    "O5": dict(marche="nas", nom="Ouverture New York 5 min", tf="M5", fin=22 * 60 + 55, maxi=1),
    "OQ": dict(marche="nas", nom="Ouverture New York 15 min", tf="H1", fin=22 * 60 + 55, maxi=1),
    "OD": dict(marche="nas", nom="Ouverture New York 30 min", tf="H1", fin=22 * 60 + 55, maxi=1),
    "OH": dict(marche="nas", nom="Ouverture New York 60 min", tf="H1", fin=22 * 60 + 55, maxi=1),
    "RN": dict(marche="nas", nom="Range New York 8h45-9h05", tf="M30", fin=23 * 60, maxi=1),
    "ST": dict(marche="nas", nom="Supertrend 15m", tf="M15", fin=None, maxi=5),
    "IC": dict(marche="nas", nom="Ichimoku 15m", tf="M15", fin=None, maxi=5),
    "CC": dict(marche="nas", nom="CCI ±300", tf="M15", fin=None, maxi=5),
    "CB": dict(marche="nas", nom="Compression Bollinger/Keltner", tf="M15", fin=None, maxi=5),
    "MM": dict(marche="nas", nom="Moyenne 200 (achat seul)", tf="M15", fin=None, maxi=5),
    "DN": dict(marche="nas", nom="Dual Thrust", tf="M15", fin=23 * 60 + 5, maxi=1),
    "ZN": dict(marche="nas", nom="Zone de bruit", tf="H1", fin=22 * 60 + 55, maxi=5),
    "R4": dict(marche="nas", nom="Barre étroite NR7 4h", tf="M5", fin=23 * 60 + 5, maxi=5),
    "IB": dict(marche="nas", nom="Inside bar 4h", tf="M5", fin=None, maxi=5),
}
RISQUE_MIN = {"or": 0.3, "nas": 3.0}  # distance minimale du SL


# ───────────── indicateurs ─────────────
def ema(s, n):
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def rma(s, n):
    return s.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def vrai_range(d):
    p = d["Close"].shift()
    return pd.concat([d["High"] - d["Low"], (d["High"] - p).abs(), (d["Low"] - p).abs()], axis=1).max(axis=1)


def supertrend(d, n=10, mult=3.0):
    """Sens (1 / -1) et ligne du Supertrend."""
    at, mid, c = rma(vrai_range(d), n).to_numpy(), ((d["High"] + d["Low"]) / 2).to_numpy(), d["Close"].to_numpy()
    hi, lo, sens = mid + mult * at, mid - mult * at, np.ones(len(c))
    for i in range(1, len(c)):
        if at[i - 1] != at[i - 1]:
            continue
        if not (hi[i] < hi[i - 1] or c[i - 1] > hi[i - 1]):
            hi[i] = hi[i - 1]
        if not (lo[i] > lo[i - 1] or c[i - 1] < lo[i - 1]):
            lo[i] = lo[i - 1]
        sens[i] = 1 if c[i] > hi[i - 1] else -1 if c[i] < lo[i - 1] else sens[i - 1]
    return pd.Series(sens, d.index), pd.Series(np.where(sens > 0, lo, hi), d.index)


# ───────────── outils de temps ─────────────
def _minutes(t):
    return np.asarray(t.hour * 60 + t.minute)


def _hier(D, serie, t):
    """Valeur de la dernière journée terminée avant chaque moment `t`."""
    k = D.index.normalize().searchsorted(t.normalize(), side="left") - 1
    a = np.asarray(serie, float)
    return np.where(k >= 0, a[np.clip(k, 0, len(a) - 1)], np.nan)


def _jour(D, serie, t):
    """Valeur de la journée en cours (NaN si elle n'est pas encore dans D)."""
    j = D.index.normalize()
    k = j.searchsorted(t.normalize(), side="left")
    a = np.asarray(serie, float)
    ok = (k < len(a)) & (np.asarray(j)[np.clip(k, 0, len(a) - 1)] == np.asarray(t.normalize()))
    return np.where(ok, a[np.clip(k, 0, len(a) - 1)], np.nan)


def _range(m5, a, b, t, mini):
    """Plus haut et plus bas du jour entre les minutes a et b (heure serveur), pour chaque moment `t`. NaN s'il manque des bougies."""
    k = _minutes(m5.index)
    w = m5[(k >= a) & (k < b)]
    g = w.groupby(w.index.normalize())
    r = pd.DataFrame(dict(h=g["High"].max(), l=g["Low"].min(), n=g["High"].count()))
    r = r[r["n"] >= mini]
    j = t.normalize()
    return r["h"].reindex(j).to_numpy(float), r["l"].reindex(j).to_numpy(float)


def _vwap(m5, t):
    """Prix moyen du jour pondéré par le volume, sur les bougies 5m terminées avant `t`."""
    j = m5.index.normalize()
    ty, v = (m5["High"] + m5["Low"] + m5["Close"]) / 3, m5["Volume"].clip(lower=1)
    vw = (ty * v).groupby(j).cumsum() / v.groupby(j).cumsum()
    k = m5.index.searchsorted(t, side="left") - 1
    ok = (k >= 0) & (np.asarray(j)[np.clip(k, 0, None)] == np.asarray(t.normalize()))
    return np.where(ok, vw.to_numpy()[np.clip(k, 0, None)], np.nan)


def _neuf(s):
    """Vrai seulement à la première bougie où la condition devient vraie."""
    return s & ~s.shift(1, fill_value=False)


def _sortie(t, L, S, sl, sls=None, tp=np.nan, tps=None, xl=False, xs=False, tr=np.nan):
    """Assemble la table de décision."""
    L, S = np.asarray(L, bool), np.asarray(S, bool)
    n = len(t)
    f = lambda x: np.broadcast_to(np.asarray(x, float), n)
    b = lambda x: np.broadcast_to(np.asarray(x, bool), n)
    sls, tps = sl if sls is None else sls, tp if tps is None else tps
    sig = np.where(L, 1, np.where(S, -1, 0))
    return pd.DataFrame(dict(sig=sig, sl=np.where(sig >= 0, f(sl), f(sls)), tp=np.where(sig >= 0, f(tp), f(tps)),
                             xl=b(xl), xs=b(xs), tr=f(tr)), index=t)


# ───────────── stratégies ─────────────
def _cassure(d, t, haut, bas, fenetre, sl_achat, sl_vente, achat_ok=True, vente_ok=True):
    """Clôture au-delà d'un niveau du jour, dans une fenêtre horaire."""
    c = d["Close"].to_numpy()
    with np.errstate(invalid="ignore"):
        return _sortie(t, fenetre & (c > haut) & achat_ok, fenetre & (c < bas) & vente_ok, sl_achat, sl_vente)


def _tendance(code, d, t):
    """Stratégies d'indicateurs : signal à la clôture, sortie sur l'indicateur."""
    C, H, L = d["Close"], d["High"], d["Low"]
    at = rma(vrai_range(d), 14)
    if code in ("ST", "S4"):
        sens, ligne = supertrend(d)
        chaud = at.notna()
        return _sortie(t, (sens > 0) & (sens.shift() < 0) & chaud, (sens < 0) & (sens.shift() > 0) & chaud, ligne, xl=sens < 0, xs=sens > 0, tr=ligne)
    if code == "IC":
        md = lambda n: (H.rolling(n).max() + L.rolling(n).min()) / 2
        tk, kj = md(9), md(26)
        sa, sb = ((tk + kj) / 2).shift(26), md(52).shift(26)
        up, dn = (C > np.maximum(sa, sb)) & (tk > kj), (C < np.minimum(sa, sb)) & (tk < kj)
        return _sortie(t, _neuf(up), _neuf(dn), -2 * at, xl=C < kj, xs=C > kj)
    if code == "CC":
        m = (H + L + C) / 3
        x = m.to_numpy()
        dev = np.full(len(x), np.nan)
        if len(x) >= 20:
            w = np.lib.stride_tricks.sliding_window_view(x, 20)
            dev[19:] = np.abs(w - w.mean(axis=1, keepdims=True)).mean(axis=1)
        cci = (m - m.rolling(20).mean()) / (0.015 * pd.Series(dev, d.index))
        return _sortie(t, (cci > 300) & (cci.shift() <= 300), (cci < -300) & (cci.shift() >= -300), -3 * at, xl=cci <= 0, xs=cci >= 0)
    if code == "CB":
        mb, sd = C.rolling(20).mean(), C.rolling(20).std()
        serre = 2 * sd < 1.5 * rma(vrai_range(d), 20)
        fin = serre.shift(1, fill_value=False) & ~serre
        return _sortie(t, fin & (C > mb), fin & (C < mb), -2 * at, xl=C < mb, xs=C > mb)
    if code == "EM":
        x = np.sign(ema(C, 20) - ema(C, 50))
        return _sortie(t, (x > 0) & (x.shift() < 0), (x < 0) & (x.shift() > 0), -2 * at, xl=x < 0, xs=x > 0)
    if code in ("M2", "MM"):
        s = C.rolling(200).mean()
        up = C > s
        return _sortie(t, _neuf(up & s.notna()), np.zeros(len(d), bool), -3 * at, xl=~up)
    if code == "RE":
        e20, e50, e200 = ema(C, 20), ema(C, 50), ema(C, 200)
        up = (L.rolling(5).min() <= e20) & (C > e20) & (C > H.shift()) & (e20 > e50) & (e50 > e200)
        dn = (H.rolling(5).max() >= e20) & (C < e20) & (C < L.shift()) & (e20 < e50) & (e50 < e200)
        return _sortie(t, _neuf(up), _neuf(dn), -2 * at, tp=-4 * at)
    raise KeyError(code)


def _zone_bruit(d, m5, D, t, k):
    """Zone de bruit (Zarattini) : sortie du mouvement habituel depuis 8h de New York, jugée à chaque heure pleine."""
    prix = d["Close"].to_numpy()  # clôture de la bougie 1h = prix à l'heure pleine
    k8 = _minutes(d.index)
    ouv = d["Open"][k8 == 900]
    ouv.index = ouv.index.normalize()
    so = ouv.reindex(t.normalize()).to_numpy(float)
    heure = (k > 900) & (k < 1380)
    ec = pd.Series(np.where(heure, np.abs(prix / so - 1), np.nan), index=t)
    moy = ec.dropna().groupby(_minutes(ec.dropna().index)).transform(lambda z: z.shift().rolling(14).mean()).reindex(t).to_numpy()
    c1 = _hier(D, D["Close"], t)
    hi, lo = np.maximum(so, c1) * (1 + moy), np.minimum(so, c1) * (1 - moy)
    vw = _vwap(m5, t)
    A = _hier(D, rma(vrai_range(D), 20), t)
    with np.errstate(invalid="ignore"):
        return _sortie(t, heure & (prix > hi), heure & (prix < lo), -A, xl=heure & (prix < np.fmax(hi, vw)), xs=heure & (prix > np.fmin(lo, vw)))


def _barre4h(code, d, h4, t, k):
    """NR7 et inside bar en 4h : cassure du plus haut ou du plus bas de la dernière bougie 4h terminée."""
    H, L, C = h4["High"], h4["Low"], h4["Close"]
    R = H - L
    if code == "R4":
        ok = R <= R.rolling(7).min() + 1e-9
        a_ok = v_ok = ok
    else:
        e200 = ema(C, 200)
        ins = (H < H.shift()) & (L > L.shift()) & e200.notna()
        a_ok, v_ok = ins & (C > e200), ins & ~(C > e200)
    # dernière bougie 4h terminée au moment t ; elle ne vaut que pour la bougie 4h suivante
    z = h4.index.searchsorted(t, side="left") - 1
    fini = np.asarray(h4.index)[np.clip(z, 0, None)] + np.timedelta64(240, "m") <= np.asarray(t)
    z = np.where(fini, z, z - 1)
    bon = z >= 0
    z = np.clip(z, 0, None)
    g = lambda s: np.asarray(s)[z]
    c, h, l, r = d["Close"].to_numpy(), g(H), g(L), g(R)
    tab = _sortie(t, bon & g(a_ok) & (c > h), bon & g(v_ok) & (c < l), l, h,
                  *((h + 2 * r, l - 2 * r) if code == "IB" else (np.nan, np.nan)))
    tab["cle"] = np.asarray(h4.index)[z]  # une seule entrée par sens et par bougie 4h
    return tab


# SL maximal, en part de l'ATR journalier (14 jours). Au test 2021-2026, à lot fixe : mieux pour Dual Thrust, presque pareil pour
# la Zone de bruit Nasdaq. Pour toutes les autres stratégies, un SL plus proche fait gagner moins : elles gardent le leur.
SL_MAX_ATR = {"DO": 0.5, "DN": 0.5, "ZN": 0.5}


def table(code, B):
    """Table de décision de la stratégie `code` sur toutes les bougies fournies."""
    tab = _table(code, B)
    if code in SL_MAX_ATR:
        d, D = B[CATALOGUE[code]["tf"]], B["D1"]
        prix, sl = d["Close"].to_numpy(), tab["sl"].to_numpy()
        dist = np.where(sl > 0, (prix - sl) * tab["sig"].to_numpy(), -sl)
        maxi = SL_MAX_ATR[code] * _hier(D, rma(vrai_range(D), 14), tab.index)
        with np.errstate(invalid="ignore"):
            tab["sl"] = np.where((tab["sig"] != 0) & (dist > maxi), -maxi, sl)
    return tab


def _table(code, B):
    q = CATALOGUE[code]
    d, D, m5 = B[q["tf"]], B["D1"], B["M5"]
    t = d.index + pd.Timedelta(minutes=DUREE[q["tf"]])
    k = _minutes(t)
    if code in ("ST", "S4", "IC", "CC", "CB", "EM", "M2", "MM", "RE"):
        return _tendance(code, d, t)
    if code in ("ZO", "ZN"):
        return _zone_bruit(d, m5, D, t, k)
    if code in ("R4", "IB"):
        return _barre4h(code, d, B["H4"], t, k)
    H, L, C = D["High"], D["Low"], D["Close"]
    journee = (k >= 65) & (k < 1260)
    prix = d["Close"].to_numpy()
    if code == "BK":
        h, l = _range(m5, 185, 365, t, 30)
        return _cassure(d, t, h, l, (k >= 365) & (k < 1135), -0.01 * prix, -0.01 * prix)
    if code in ("DO", "DN"):
        rr = np.maximum(H.rolling(4).max() - C.rolling(4).min(), C.rolling(4).max() - L.rolling(4).min())
        o, r = _jour(D, D["Open"], t), 0.5 * _hier(D, rr, t)
        return _cassure(d, t, o + r, o - r, journee, o - r, o + r)
    if code == "HB":
        A = _hier(D, rma(vrai_range(D), 20), t)
        return _cassure(d, t, _hier(D, H, t), _hier(D, L, t), journee, -A, -A)
    if code == "N7":
        R = H - L
        ok = _hier(D, (R <= R.rolling(7).min() + 1e-9).astype(float), t) == 1
        h, l = _hier(D, H, t), _hier(D, L, t)
        return _cassure(d, t, h, l, journee & ok, l, h)
    if code in ("GN", "RN"):
        h, l = _range(m5, 945, 965, t, 4)
        w = (k >= 965) & (k < 1380)
        if code == "RN":
            return _cassure(d, t, h, l, w, l, h)
        c1 = _hier(D, C, t)
        with np.errstate(invalid="ignore"):
            return _cassure(d, t, h, l, w, l, h, prix > c1, prix < c1)
    if code in ("O5", "OQ", "OD", "OH"):
        n = {"O5": 5, "OQ": 15, "OD": 30, "OH": 60}[code]
        h, l = _range(m5, 990, 990 + n, t, n // 5)
        return _cassure(d, t, h, l, (k >= 990 + n) & (k < 1375), l, h)
    if code == "RP":
        ibs = _hier(D, (C - L) / (H - L).replace(0, np.nan), t)
        A = _hier(D, rma(vrai_range(D), 20), t)
        p = t.tz_localize(None)
        # 8h à Paris : comparée à l'heure serveur par le fuseau de New York (décalages d'été différents)
        paris = ((p - pd.Timedelta(hours=7)).tz_localize("America/New_York", ambiguous="NaT", nonexistent="NaT").tz_convert("Europe/Paris"))
        h = np.asarray(paris.hour)
        with np.errstate(invalid="ignore"):
            return _sortie(t, (h == 8) & (ibs < 0.2), np.zeros(len(d), bool), -1.5 * A, xl=(h >= 8) & (ibs > 0.5))
    raise KeyError(code)


def decision(code, B, maintenant, tolerance=9):
    """Dernière décision valable à l'heure serveur `maintenant` (Timestamp sans fuseau), ou None.
    `tolerance` : âge maximal, en minutes, de la clôture qui a donné la décision."""
    tab = table(code, B)
    tab = tab[tab.index <= maintenant]
    if not len(tab):
        return None
    if (maintenant - tab.index[-1]).total_seconds() > tolerance * 60:
        return None
    r = tab.iloc[-1].to_dict()
    r["t"] = tab.index[-1]
    return r
