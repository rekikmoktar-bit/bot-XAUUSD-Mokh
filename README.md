# Bot XAUUSD (5m · 15m · 1h) → Telegram, avec analyse de Claude avant chaque signal

## Comment ça marche
1. L'indicateur **Confluence Pro** repère un trade possible (entrée, SL, TP1, TP2, TP3).
2. Le bot prépare un dossier complet :
   - le graphique ;
   - les niveaux clés : plus haut et plus bas d'hier, range de la session Asie, sommets et creux récents, chiffres ronds ;
   - les tendances 15m et 1h, la volatilité, la session en cours ;
   - les annonces économiques USD du jour.
3. **Claude** analyse ce dossier selon les principes des grands traders (tendance, supports et résistances, liquidité, sessions, annonces, gestion du risque) et donne une note sur 10 : 9-10 à prendre, 8 presque valide, 7 risqué, 6 ou moins non validé.
4. Seuls les trades **validés** arrivent sur Telegram : le graphique, puis le signal et l'analyse de Claude. Le bot suit ensuite ces trades et te signale chaque TP1, TP2, TP3 ou SL touché.
5. Le **vendredi soir**, tu reçois le **bilan de la semaine** : R gagnés, R perdus et net. Le bilan dit aussi ce qu'auraient donné les signaux que Claude a écartés, pour vérifier qu'il a eu raison de les rejeter.

Les signaux tombant à moins de 30 minutes d'une annonce USD à fort impact (CPI, NFP, FOMC…) sont bloqués automatiquement.

## Nouveautés v3 (multi-stratégies)
- **🗳️ Vote de 5 stratégies de fond** : tendance D1 (EMA 50), momentum 60 jours, tendance H4, tendance H1 et régime de marché. **La majorité suffit (3 sur 5)**, puis Claude donne sa note. Avec moins de 3, le signal part seulement si Claude lui donne au moins 8/10, et le message indique « Signal isolé ». Les autres sont suivis en silence et comptés dans le bilan du vendredi.
- **⚡ News trade** : après une annonce USD à fort impact, le bot compare le chiffre publié à l'attendu (CPI, Core CPI, PPI, emploi, salaires, chômage : source officielle BLS) et regarde la 1re bougie 5m. Si elle fait au moins 1 ATR (15m) et que le chiffre ne dit pas le contraire, il propose un achat (hausse) ou une vente (baisse), marqué **NEWS TRADE**. Pour les autres annonces (FOMC, PCE, ventes au détail…), le chiffre n'est pas vérifié par le bot et le message le dit. Les 30 minutes avant une annonce restent bloquées.
- **📈 Méthode Tendance H1** : cassure de 20 bougies, repli sur l'EMA 20, cassure ou prise de liquidité du plus haut/bas de la veille. SL = 2 ATR (1h).
- **🌙 Silence de minuit à 8h (Paris)** : aucun nouveau trade. Le bot continue d'analyser, et les TP/SL d'un trade déjà envoyé arrivent sans sonnerie.
- **Analyse du soir (vers 21h30, du dimanche au jeudi)** : D1, H4, H1, niveaux, positions des fonds (CFTC), annonces du lendemain, leçon du jour. Claude la relit avant chaque trade du lendemain. **☀️ Récap du matin** à 8h du lundi au vendredi : sens du jour, Asian High / Low (0h-8h Paris), niveaux, news avec attendu et précédent, déroulé possible, scénarios, trades en cours.
- **🏁 SL touché = trade terminé** : un seul message final, puis plus rien sur ce trade. Les prix du trade sont figés à l'envoi. SL = -1R, TP1 = +1R, TP2 = +2R, TP3 = +3R.
- **Prix** : Hyperliquid GOLD calé sur l'or au comptant, plus proche de MT5 que PAXG (gardé en secours et pour le carnet).

| Stratégies d'accord (XAUUSD 2021-2026, 8h-24h, frais 0,40 $) | Résultat moyen par trade |
|---|---|
| 5/5 | **+0,08R** |
| 4/5 | -0,06R |
| 3/5 | -0,09R |
| 2/5 ou moins | environ -0,10R |
| Tous les trades à la majorité (3/5 ou plus) | -0,03R |

News trades (2021-2023) : +0,13R quand le chiffre confirme la 1re bougie (76 cas), -0,08R en général.
La note de Claude ne peut pas être testée sur le passé : c'est elle qui doit faire le tri à 3/5 et 4/5.

| Réglage | Rôle |
|---|---|
| `quiet_hours_paris` | heures sans nouveau trade |
| `vote_min` | nombre de stratégies d'accord exigé (3 ; mets 5 pour l'accord complet) |
| `vote_solo_note` | note Claude minimum pour un signal sans majorité (8) |
| `news_trades`, `news_min_atr`, `news_sl_atr`, `news_after_minutes` | news trades : activer, mouvement minimum, SL, durée |
| `vote_required` | `false` : désactive le vote |
| `trend_enabled`, `trend_sl_atr` | méthode Tendance H1 et taille de son SL |
| `evening_analysis_paris`, `morning_note` | heure de l'analyse du soir, point du matin |
| `confluence_timeframes`, `ob_timeframes`, `ict_timeframes` | unités de temps de chaque méthode |

## Nouveautés v2 (outils du pack « Day Trader skill », adaptés à l'or)
- **⏳ Time Machine** : avant l'envoi, chaque signal est rejoué 10 000 fois sur les 8 heures suivantes, avec les bougies passées du même moment de la journée. Le message indique la probabilité que le TP1, le TP2 ou le TP3 soit touché avant le SL, et rappelle l'historique des signaux passés de même sens. C'est une simulation, pas une prédiction. Claude la reçoit aussi dans son analyse.
- **🛡️ Contrôle du risque PASS / BLOCK** : un trade qui dépasse tes limites n'est jamais envoyé. La taille est arrondie au lot (0,01), et le trade est bloqué si même 0,01 lot ferait perdre plus que ton risque max, si le gain:risque moyen est trop faible, si le stop est trop serré pour le spread, ou s'il reste moins de 2 heures avant la fermeture du vendredi. La fenêtre horaire et le nombre de trades par jour existent aussi, mais sont désactivés par défaut.
- **📐 Cassure du range d'ouverture** : nouveau déclencheur, la 1re bougie qui CLÔTURE au-dessus du haut (ou sous le bas) des 15 premières minutes de Londres (08:00) ou de New York (09:30), dans les 2 heures suivantes.
- **📰 Titres de presse sur l'or** (Yahoo Finance) transmis à Claude, comme des pistes et non comme des faits.
- **⏰ Rappel du vendredi** à 16:30 (New York) si un trade envoyé est encore ouvert.
- Le bilan du vendredi indique pourquoi les signaux ont été écartés (Claude, annonces, risque) et ce qu'ils auraient donné.

## Commandes Telegram
Écris-les à ton bot. Il répond dans les 5 minutes, à son prochain passage, et seulement à toi : les autres chats sont ignorés.
- **/test** : vérifie toutes les fonctionnalités (Telegram, prix 5m et 15m, indicateur, Time Machine, contrôle du risque, calendrier, titres de presse, Claude) et répond 🟢, 🟡 ou 🔴 avec le détail. Il envoie aussi un **FAUX signal** sur les prix actuels, analysé par Claude, clairement marqué TEST : ne le trade pas.
- **/matin** : récapitulatif du jour.
- **/plan** : refait l'analyse du soir maintenant.
- **/bilan** : bilan de la semaine en cours, puis résultats réels de la semaine et du mois (FTMO et démo).
- **/ftmo, /demo, /balke, /nasdaq** : affichent aussi le résultat de la semaine (depuis lundi 0h) et du mois (depuis le 1er), lu chez le broker, frais compris, trades terminés seulement. Le ratio est donné en R (gain ou perte ÷ risque au SL) pour les trades du bot ; les trades à la main restent en $.
- **/r** : tes R réels de la semaine, d'après tes réponses aux boutons.

### 👤 Trades pris : No trade / 1 position / 3 positions
Sous chaque trade, 3 boutons : **❌ No trade**, **1️⃣ 1 position**, **3️⃣ 3 positions**. Tu peux répondre à tout moment, même après la fin du trade (et changer d'avis). Le bot lit ta réponse à son passage suivant (5 minutes max).
- 1 position : fermée au TP1 → SL = -1R, TP1 = +1R.
- 3 positions : la 1re au TP1, la 2e au TP2, la 3e au TP3 ; les positions restantes suivent le SL du bot. SL = -3R · TP1 puis break-even = +1R · TP2 puis SL au TP1 = 1 + 2 + 1 = +4R · TP3 = 1 + 2 + 3 = +6R.
- Chaque message TP/SL affiche ton résultat, et le bilan du vendredi ajoute « Tes trades réellement pris ».
- **/demo** : compte démo PU Prime (solde, positions ouvertes, réglages).

### ⚡ Compte démo PU Prime : exécution des trades
Deux modes, en même temps :
- **Automatique** : chaque trade **5/5** (hors nuit, annonces et risque bloqué), même noté bas par Claude, et chaque trade **À PRENDRE (9-10/10)** est passé tout seul sur le compte démo ; un message ⚡ le confirme.
- **Bouton « ⚡ Exécuter sur démo »** sous chaque trade envoyé (même 8/10, 7/10 ou non validé) : exécution immédiate. Le bot écoute Telegram entre ses passages, donc l'exécution prend quelques secondes en général, et 5 minutes au pire.

Comment l'ordre est passé : 4 positions (TP1, TP2, TP3, TP4 à 4R ; au TP3 le SL de la 4e monte au TP2 ; refus si la perte au SL dépasse 100 $ par palier) au marché, avec le SL du bot. Lot de chaque position : 0,01 par tranche de 2000 $ de solde (100 000 $ → 3 × 0,50), à la hausse comme à la baisse. Le SL passe au break-even après TP1, puis au niveau du TP1 après TP2. Quand le bot clôt le trade, les positions encore ouvertes sont fermées. L'ordre est refusé si le trade est terminé, si le TP1 est déjà touché, si le prix est parti de plus de 0,5R vers le TP1 ou si le signal a plus de 4 h. **Le bot refuse tout compte qui n'est pas un compte DÉMO.**

Mise en place (une seule fois) :
1. Ouvre un compte **démo MT5** chez PU Prime.
2. Sur **brokersocket.com**, connecte ce compte (serveur PUPrime-Demo, essai démo gratuit 30 jours sans carte, puis environ 9 $/mois).
3. Crée une **clé API** (menu API key) et note l'identifiant du compte (`acc_…`).
4. Dans GitHub : **Settings → Secrets and variables → Actions**, ajoute `BROKERSOCKET_API_KEY` et `BROKERSOCKET_ACCOUNT_ID`.
5. Envoie **/demo** au bot pour vérifier.

| Réglage du bloc `demo` | Rôle |
|---|---|
| `actif` | interrupteur général |
| `execution_auto`, `auto_niveaux`, `auto_votes` | exécution automatique ; `["PRENDRE"]` = 9-10/10 ; `auto_votes` 5 = tous les trades 5/5 (mets 3 pour 3/5 et plus) |
| `bouton_execution` | bouton ⚡ sous chaque trade |
| `positions` | 4 (TP1 à TP4), 3 (TP1, TP2, TP3) ou 1 (TP1) |
| `lot_par_palier`, `palier_usd`, `max_lots_par_position` | taille de chaque position : 0,01 lot par 2000 $ |
| `symbole` | symbole de l'or chez le broker (trouvé tout seul si c'est XAUUSD.s par exemple) |
| `ecart_max_r`, `age_max_minutes` | refus si le prix est déjà trop parti ou si le signal est trop vieux |
| `suivre_sl_du_bot`, `fermer_a_la_fin_du_bot` | break-even / SL au TP1, fermeture à la fin du trade du bot |
| `ecoute_secondes` | temps d'écoute de Telegram après chaque passage, pour un bouton exécuté en quelques secondes |

Tes autres réglages ne changent pas : le compte démo n'utilise que ce bloc.

Le même test se lance aussi depuis GitHub : **Actions → Bot XAUUSD → Run workflow**, coche la case **Test**, puis **Run workflow**.

---

## Si tu as déjà installé la version précédente sur GitHub
1. Remplace **bot.py**, **config.json** et **README.md** : **Add file → Upload files**, glisse les 3 fichiers, puis **Commit changes**. GitHub remplace les anciens. Ne touche pas à **state.json**.
2. Remplace le contenu de `.github/workflows/bot.yml` : clique sur le fichier, puis sur le ✏️ crayon, colle le nouveau contenu, puis **Commit changes**. Il contient maintenant la ligne `ANTHROPIC_API_KEY` : sans elle, Claude n'analyse jamais les signaux.
3. Vérifie que le secret `ANTHROPIC_API_KEY` existe (étape A ci-dessous).

---

## A. Créer ta clé API Claude (payante à l'usage)
1. Va sur **platform.claude.com** et crée un compte (ou connecte-toi).
2. Dans **Billing** (facturation), ajoute des crédits. C'est un paiement à l'avance : tu ne paies que ce que le bot consomme.
3. Conseillé : dans **Limits**, fixe une **limite de dépense mensuelle**, par exemple 10 $. Le bot ne pourra jamais la dépasser.
4. Va dans **API Keys → Create Key**, donne-lui un nom (par exemple `bot-xauusd`) et **copie la clé** (elle commence par `sk-ant-`). Elle ne s'affiche qu'une seule fois.
5. Sur GitHub, dans ton projet, va dans **Settings → Secrets and variables → Actions → New repository secret** :
   - **Name** : `ANTHROPIC_API_KEY`
   - **Secret** : colle ta clé (sans guillemets ni espaces)
   - Clique sur **Add secret**

Tu dois maintenant avoir **3 secrets** : `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID` et `ANTHROPIC_API_KEY`.

**Coût estimé :** Claude n'est appelé que lorsqu'un signal apparaît, pas toutes les 5 minutes. Avec Claude Sonnet 5.5, compte environ 2 centimes par signal analysé. Avec Claude Haiku 5.5, moins d'un dixième de centime, mais l'analyse est moins fine. Ce sont des estimations : ta consommation réelle s'affiche dans **Usage** sur platform.claude.com.

---

## B. Installation complète (si tu pars de zéro)
1. Sur github.com, clique sur **+ → New repository**. Nom : `bot-xauusd`, choisis **Public**, coche **Add a README file**, puis **Create repository**.
2. Clique sur **Add file → Upload files**, glisse **bot.py**, **config.json** et **requirements.txt**, puis **Commit changes**.
3. Clique sur **Add file → Create new file**, nom : `.github/workflows/bot.yml`, colle le contenu de bot.yml, puis **Commit changes**.
4. Dans **Settings → Secrets and variables → Actions**, crée les 3 secrets (voir l'étape A).
5. Dans **Settings → Actions → General**, coche **Read and write permissions**, puis **Save**.
6. Dans **Actions → Bot XAUUSD**, clique sur **Run workflow → Run workflow**. Tu reçois « 🤖 Bot XAUUSD démarré … avec analyse Claude ».

---

## Réglages (config.json)
| Réglage | Rôle |
|---|---|
| `"ai_review"` | `true` = Claude analyse chaque signal · `false` = tous les signaux sont envoyés sans analyse |
| `"ai_model"` | `"claude-sonnet-5-5"` (analyse la plus fine) ou `"claude-haiku-5-5"` (beaucoup moins cher) |
| `"ai_take_min"`, `"ai_almost_min"`, `"ai_risky_min"` | notes de Claude (qualité du trade sur 10) : 9-10 à prendre, 8 presque valide, 7 risqué, en dessous non validé |
| `"send_rejected"` | `true` = tu reçois aussi les trades non validés et leur suivi TP1/TP2/TP3/SL |
| `"if_ai_fails"` | `"send"` = si Claude ne répond pas, le signal t'est envoyé quand même, avec un avertissement · `"skip"` = rien n'est envoyé |
| `"news_filter"` / `"news_block_minutes"` | bloque les signaux autour des annonces USD à fort impact (30 min par défaut) |
| `"timeframes"` | `["5m", "15m"]` |
| `"min_score"` | score minimum de l'indicateur avant analyse. À 3, Claude a plus de signaux à trier |
| `"account_size"`, `"risk_percent"` | servent au calcul du risque en $ et de la taille de position |
| `"orb_trigger"`, `"orb_minutes"`, `"orb_window_minutes"` | cassure du range d'ouverture : `true`/`false`, durée du range (15 min), fenêtre de cassure (120 min) |
| `"time_machine"`, `"tm_simulations"`, `"tm_horizon_hours"` | Time Machine : `true`/`false`, nombre de séances simulées (10 000), horizon (8 h) |
| `"tm_min_tp1_percent"` | 0 = la Time Machine informe seulement · par ex. 45 = n'envoie pas un signal dont le TP1 sort avant le SL dans moins de 45 % des simulations |
| `"oz_per_lot"`, `"lot_step"`, `"min_lot"` | taille de ton broker : 100 oz par lot, pas de 0,01, minimum 0,01 |
| `"min_reward_risk"` | gain:risque moyen minimum avec tes TP partiels (1,5 par défaut ; tes réglages donnent 2,01) |
| `"min_stop_usd"` | stop minimum en $ (1 $), sinon le spread le déclenche |
| `"entry_window_paris"` | fenêtre d'entrée, par ex. `["08:00", "22:00"]` · `["00:00", "24:00"]` = toute la journée (défaut) |
| `"max_trades_per_day"` | nombre max de trades envoyés par jour (20 par défaut) |
| `"friday_last_entry_ny"`, `"friday_close_warning_ny"` | plus de nouveaux trades le vendredi après 15:00 (New York) · rappel de fermeture à 16:30 |

## Bon à savoir
- **Une seule position par unité de temps.** Quand Claude écarte un signal, le bot le suit quand même « à blanc » jusqu'à sa clôture, pour le bilan. Pendant ce temps, aucun nouveau signal n'est proposé sur cette unité de temps.
- **Le stop journalier (-3R)** ne compte que les trades qui t'ont réellement été envoyés.
- **Retards possibles.** GitHub lance le bot toutes les 5 minutes au mieux, avec parfois 5 à 20 minutes de retard. Un signal déjà terminé au moment de l'analyse n'est pas envoyé.
- **Prix.** Les prix viennent de Kraken PAXG/USD, ou de Binance XAUUSDT si Binance est accessible. Ils peuvent différer de quelques dollars de ton broker : fie-toi aux **distances en $**.
- **Claude peut se tromper.** Regarde le bilan : si les signaux écartés auraient rapporté plus que les signaux validés plusieurs semaines de suite, baisse `"ai_take_min"` ou désactive l'analyse.
- Ce n'est pas un conseil financier. Observe plusieurs semaines avant de trader en réel.

## Boutons rapides (facultatif, Cloudflare gratuit)

Sans cela, un clic sur un bouton n'est lu qu'au passage suivant du bot. Avec, le ✅ s'affiche tout de suite.

1. Crée un compte sur cloudflare.com, puis ouvre **Workers & Pages** une fois pour choisir ton adresse `workers.dev`.
2. Crée un jeton API avec le modèle **Edit Cloudflare Workers** et note ton **Account ID**.
3. Sur GitHub : **Settings → Secrets and variables → Actions**, ajoute `CLOUDFLARE_API_TOKEN` et `CLOUDFLARE_ACCOUNT_ID`.
4. **Actions → Boutons rapides → Run workflow** (`installer`).

Pour revenir en arrière : même workflow avec `desactiver`.

## FTMO Challenge (compte séparé)
1. Relier le compte FTMO MT5 dans Brokersocket (jamais de mot de passe dans le dépôt).
2. Ajouter le secret GitHub `FTMO_ACCOUNT_ID` (et `FTMO_API_KEY` si la clé diffère).
3. Réglages : bloc `ftmo` de config.json (4 × 0,01 lot par tranche de `palier_usd` = 10 000 $, stop du jour 200 $). Commande Telegram : `/ftmo`.

## Range Balke (démo et FTMO)
- Range de 3h05 à 6h05, heure serveur MT5 (2h05-5h05 à Paris). Prix au-dessus : achat. En dessous : vente. 1 achat et 1 vente par jour au plus.
- Entrée à partir de 8h (Paris), 1 position, SL à 1 %, pas de TP, sortie vers 17h55.
- Sans vote ni note de Claude. Sur FTMO : 1 × 0,02 lot fixe et les limites de perte du bloc `ftmo` ; `"ftmo": false` dans le bloc `balke` l'arrête.
- Réglages : bloc `balke` de config.json (`"actif": false` pour l'arrêter). Commande Telegram : `/balke`.

## Lot par compte dans les annonces
Chaque annonce affiche, pour la démo et pour FTMO : le solde, le nombre de positions et le lot que le bouton passerait, la perte au SL, et la raison si le bouton refusait le trade. Le calcul est refait au moment du clic.

## Nasdaq (US100, démo et FTMO)
Trois stratégies mécaniques, réglées dans le bloc `nasdaq` de `config.json` :
- **repli** : achat à 8h (Paris) après une clôture dans les 20 % les plus bas de la veille ; sortie à 8h après une clôture dans la moitié haute ; SL 1,5 ATR.
- **volatilite** : écart d'un demi-range de la veille avec l'ouverture du jour ; SL à l'ouverture du jour ; sortie vers 22h.
- **ouverture** : cassure du range 9h30-10h00 de New York ; SL de l'autre côté ; sortie vers 21h40.

Lot : `lot_par_palier` par tranche de `palier_usd` (démo) ou `palier_ftmo_usd` (FTMO). Sur FTMO, le lot baisse si la perte au SL dépasse `perte_max_signal_usd`. Le vote /5 et la note de Claude /10 sont informatifs.
Sur FTMO, les limites du bloc `ftmo` comptent l'or et le Nasdaq ensemble. `"ftmo": false` ou `"actif": false` arrête les nouveaux trades (les positions ouvertes restent suivies). Commande : /nasdaq.
