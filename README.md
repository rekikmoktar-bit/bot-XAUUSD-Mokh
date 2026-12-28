# Bot or (XAUUSD) et Nasdaq (US100) : Telegram + 3 comptes MT5

Le bot tourne sur GitHub Actions toutes les 5 minutes. Il lit les prix, calcule les stratégies, passe les ordres par Brokersocket et t'écrit sur Telegram.

## Les 3 comptes

| Compte | But | Risque par signal | Arrêts automatiques |
|---|---|---|---|
| 🏆 FTMO | atteindre 11 000 $ avec le moins de risque possible | 75 $ (or 5/5, Achat sur repli), 25 $ (NR7 4h), 10 $ (Supertrend 15m), 25 $ (trade confirmé) | jour 200 $ (tout fermé à 280 $), semaine 300 $ (tout fermé), total 900 $, objectif 11 000 $ |
| 💼 Live (argent réel) | trades 5/5 seulement | 1 position de 0,01 lot fixe, un seul trade à la fois | jour : pas de nouveau trade après -15 %, semaine 50 %, 40 % sous le plus haut : tout est fermé et le live s'éteint |
| ⚡ Démo | compte joker : toutes les stratégies | or : 0,01 lot au total par 2 000 $ de solde, quel que soit le SL ; Nasdaq : 0,5 à 5 % du solde | plus de nouveau trade à -5 % (jour) ou -10 % (semaine), rien n'est fermé |

- **Lot** : risque ÷ perte du plus petit lot jusqu'au SL, recalculé à chaque trade avec la fiche du symbole chez ton broker . Si même le plus petit lot risque plus que prévu, le trade part quand même avec le plus petit lot.
- **Or 5/5** : 1 à 4 positions (TP1 à TP4), autant que le risque le permet.
- **Démo, stratégies or mécaniques** : signaux au même passage et dans le même sens = un seul trade, SL le plus proche (`regrouper`). Lot total `lot_base` ±0,01 par `lot_palier` $, jamais réduit, même si le SL est loin. L'or 5/5 suit la même règle de lot. TP1 à TP4 pour les stratégies de `tp_multi`, le SL monte à chaque TP. Croisement EMA 20/50 et Moyenne 200 n'ont pas de TP : au test 5 ans, ils deviennent perdants avec.
- **Live : 1 position de 0,01 lot** (`lot_fixe`), un seul trade du bot ouvert à la fois (`un_seul_trade`). Sur l'or 5/5, elle vise TP4 (`tp_seul`: 4) et son SL monte à chaque TP touché.
- **Live** : aucun ordre tant que tu n'as pas appuyé sur « 💼 Compte live », puis « Activer », puis « Oui ». Il s'éteint tout seul si le compte relié change ou si le gain affiché par le broker ne correspond pas au calcul du lot.
- Un compte refuse tout ordre s'il n'est pas du bon type (démo, FTMO, réel).
- Le bot ne ferme jamais tes trades passés à la main, mais il compte leur risque dans les limites FTMO.

## Stratégies

- **Or, avec vote /5 et note de Claude** : Confluence Pro 30m et Tendance 1h. Seuls les accords **5/5** partent tout seuls, sur tous les comptes actifs. La note de Claude est une information (sur la démo, un 9-10/10 part aussi).
- **FTMO et live** : seuls les trades avec un accord **5/5** partent tout seuls (`meca_votes`: 5). Les autres sont envoyés, et tu décides avec les boutons. La démo prend tout (`meca_votes`: 0).
- **Mécaniques** (`strategies.py`, mêmes règles que le backtest) :
  - or : Range Balke, Dual Thrust, Haut/bas de la veille, Croisement EMA 20/50, Moyenne 200, Repli sur EMA 20, Supertrend 4h, NR7 journalier, Range New York + sens du jour, Zone de bruit ;
  - Nasdaq : Confluence 1h, Achat sur repli, Ouverture New York 5, 15, 30 et 60 min, Range New York, Supertrend 15m, Ichimoku 15m, CCI ±300, Moyenne 200, Dual Thrust, Zone de bruit, NR7 4h, Inside bar 4h, Compression Bollinger/Keltner.
- **Confirmation /5** : nombre d'autres stratégies du même marché qui ont déjà un trade (théorique) ouvert dans le même sens. Les 4 ouvertures de New York comptent pour une seule. Si 5 autres ou plus sont d'accord (`confirmation.seuil`), le trade part tout seul sur les comptes qui ont `risque_confirme` (FTMO : 25 $ ou le plus petit lot ; live : 0,01 lot), **un seul par marché et par sens**. L'or 5/5 garde ses deux trades séparés (Confluence et Tendance) : au test, les réunir ralentit beaucoup FTMO.
- Pas d'entrée avant 8h (Paris).

## Réglages (`config.json`, bloc `comptes`)

`risques` donne le risque de chaque stratégie, par compte : en dollars (`"unite": "usd"`) ou en % du solde (`"pct"`). Une stratégie absente ou à 0 n'est pas jouée sur ce compte.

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
- **⚡ Démo trade / 🏆 FTMO trade / 💼 Live trade** : exécution immédiate sur ce compte, avec le SL de la stratégie et le lot recalculé.  Le bouton passe outre les pauses (stop du jour, un seul trade à la fois). Refus seulement si le trade est terminé, si le prix est déjà au SL, si le marché est fermé, si une limite de perte FTMO serait dépassée ou si la perte dépasse le solde live.
- Pour une stratégie que le compte ne joue pas d'habitude, le risque est `risque_bouton` (10 $ sur FTMO), ou le plus petit lot si le SL est trop loin.

## Secrets GitHub (Settings → Secrets and variables → Actions)

`TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, `ANTHROPIC_API_KEY`, `BROKERSOCKET_API_KEY`, `BROKERSOCKET_ACCOUNT_ID` (démo), `FTMO_ACCOUNT_ID`, `LIVE_ACCOUNT_ID`.
`FTMO_API_KEY` et `LIVE_API_KEY` : seulement si le compte est dans un autre espace Brokersocket. Le mot de passe MT5 ne se met jamais ici : il se tape uniquement sur brokersocket.com.

## Commandes Telegram

💼 /live · 🏆 /ftmo · ⚡ /demo · 🧩 /strategies · 📊 /bilan · /r · /matin · /plan · /test · /aide

`/test` vérifie tout (prix, comptes, symboles, stratégies, Claude) sans passer aucun ordre.
