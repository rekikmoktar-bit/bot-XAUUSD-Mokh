# Bot or (XAUUSD) et Nasdaq (US100) : Telegram + 3 comptes MT5

Le bot tourne sur GitHub Actions toutes les 5 minutes. Il lit les prix, calcule les stratégies, passe les ordres par Brokersocket et t'écrit sur Telegram.

## Les 3 comptes

| Compte | But | Lots, quelle que soit la note | Arrêts automatiques |
|---|---|---|---|
| 🏆 FTMO | atteindre 11 000 $ | 3 positions de 0,01 lot | jour 200 $ (tout fermé à 280 $), semaine 300 $ (tout fermé), total 900 $, objectif 11 000 $ |
| 💼 Live (argent réel) | petit capital | 1 position de 0,01 lot | jour : pas de nouveau trade automatique après -15 %, semaine 50 %, 40 % sous le plus haut : tout est fermé et le live s'éteint |
| ⚡ Démo | compte joker | 4 positions, chacune de 0,01 lot par 2 000 $ de solde | plus de nouveau trade automatique à -5 % (jour) ou -10 % (semaine), rien n'est fermé |

- **Automatique : seulement les 5/5**, sur les 3 comptes : « Accord 5/5 » (vote des 5 stratégies de fond) ou « Confirmation 5/5 » (5 autres stratégies ou plus dans le même sens). Tout le reste attend ton bouton.
- **Lots** (`positions`, `lot_fixe` ou `lot_palier`) : jamais réduits quand le SL est loin. Si le broker impose un minimum plus grand, c'est ce minimum.
- **Nasdaq** : lots de l'or × `nas_par_or` (12 par défaut), soit 0,12 lot pour 0,01 lot d'or : même gain ou perte sur un jour moyen (ATR 20 jours, 28/12/2026).
- **TP** : un par position (1R, 2R, 3R, 4R), le SL monte à chaque TP touché. Live : une seule position, TP à 4R (`tp_seul`). Sans TP, sortie sur le signal : Croisement EMA 20/50, Moyenne 200 et les stratégies Nasdaq, sauf Confluence 1h.
- **Limites FTMO** : si 3 positions peuvent dépasser la limite du jour (300 $) ou totale (900 $), le bot en prend 2 ou 1, et refuse seulement si une seule dépasse encore.
- **Or, signaux arrivés ensemble dans le même sens** (`regrouper`, démo) : un seul trade, avec le SL le plus proche. Trades confirmés : un seul par marché et par sens.
- **Live** : aucun ordre tant que tu n'as pas appuyé sur « 💼 Compte live », puis « Activer », puis « Oui ». Il s'éteint tout seul si le compte relié change ou si le gain affiché par le broker ne correspond pas au calcul du lot.
- Un compte refuse tout ordre s'il n'est pas du bon type (démo, FTMO, réel).
- Le bot ne ferme jamais tes trades passés à la main, mais il compte leur risque dans les limites FTMO.

## Stratégies

- **Or, avec vote /5 et note de Claude** : Confluence Pro 30m et Tendance 1h. Seuls les accords **5/5** partent tout seuls. La note de Claude est une information.
- **Mécaniques** (`strategies.py`, mêmes règles que le backtest) :
  - or : Range Balke, Dual Thrust, Haut/bas de la veille, Croisement EMA 20/50, Moyenne 200, Repli sur EMA 20, Supertrend 4h, NR7 journalier, Range New York + sens du jour, Zone de bruit ;
  - Nasdaq : Confluence 1h, Achat sur repli, Ouverture New York 5, 15, 30 et 60 min, Range New York, Supertrend 15m, Ichimoku 15m, CCI ±300, Moyenne 200, Dual Thrust, Zone de bruit, NR7 4h, Inside bar 4h, Compression Bollinger/Keltner.
- **Confirmation /5** : nombre d'autres stratégies du même marché qui ont déjà un trade (théorique) ouvert dans le même sens. Les 4 ouvertures de New York comptent pour une seule. Si 5 autres ou plus sont d'accord (`confirmation.seuil`), le trade part tout seul sur les comptes avec `confirme` (actif par défaut).
- Pas d'entrée avant 8h (Paris).

## Réglages (`config.json`, bloc `comptes`)

`strategies` : celles que le compte peut prendre tout seul en « Accord 5/5 » (les autres restent disponibles avec le bouton ou en « Confirmation 5/5 »).

| Code | Stratégie | Code | Stratégie |
|---|---|---|---|
| C3 | Confluence 30m (or) | RP | Achat sur repli |
| T1 | Tendance 1h (or) | O5 / OQ / OD / OH | Ouverture New York 5 / 15 / 30 / 60 min |
| BK | Range Balke | RN | Range New York 8h45-9h05 |
| DO / DN | Dual Thrust or / Nasdaq | ST / S4 | Supertrend 15m Nasdaq / 4h or |
| HB | Haut/bas de la veille | IC | Ichimoku 15m |
| EM | Croisement EMA 20/50 | CC | CCI ±300 |
| M2 / MM | Moyenne 200 or / Nasdaq | ZO / ZN | Zone de bruit or / Nasdaq |
| RE | Repli sur EMA 20 | R4 / IB | NR7 4h / Inside bar 4h |
| NC | Confluence 1h (Nasdaq) | CB | Compression Bollinger/Keltner |
| N7 | NR7 journalier (or) | GN | Range New York + sens du jour (or) |

## Boutons sous chaque trade

- **❌ No trade / 1️⃣ 1 position / 3️⃣ 3 positions** : ta réponse, pour compter tes R (/r).
- **⚡ Démo trade / 🏆 FTMO trade / 💼 Live trade** : exécution immédiate sur ce compte, avec le SL de la stratégie et les lots du compte.  Le bouton passe outre les pauses (stop du jour, un seul trade à la fois). Refus seulement si le trade est terminé, si le prix est déjà au SL, si le marché est fermé, si une limite de perte FTMO serait dépassée ou si la perte dépasse le solde live.

## Secrets GitHub (Settings → Secrets and variables → Actions)

`TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, `ANTHROPIC_API_KEY`, `BROKERSOCKET_API_KEY`, `BROKERSOCKET_ACCOUNT_ID` (démo), `FTMO_ACCOUNT_ID`, `LIVE_ACCOUNT_ID`.
`FTMO_API_KEY` et `LIVE_API_KEY` : seulement si le compte est dans un autre espace Brokersocket. Le mot de passe MT5 ne se met jamais ici : il se tape uniquement sur brokersocket.com.

## Commandes Telegram

💼 /live · 🏆 /ftmo · ⚡ /demo · 🧩 /strategies · 📊 /bilan · /r · /matin · /plan · /test · /aide

`/test` vérifie tout (prix, comptes, symboles, stratégies, Claude) sans passer aucun ordre.
