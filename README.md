# Bot XAUUSD (5m · 15m) → Telegram, avec analyse de Claude avant chaque signal

## Comment ça marche
1. L'indicateur **Confluence Pro** repère un trade possible (entrée, SL, TP1, TP2, TP3).
2. Le bot prépare un dossier complet :
   - le graphique ;
   - les niveaux clés : plus haut et plus bas d'hier, range de la session Asie, sommets et creux récents, chiffres ronds ;
   - les tendances 15m et 1h, la volatilité, la session en cours ;
   - les annonces économiques USD du jour.
3. **Claude** analyse ce dossier selon les principes des grands traders (tendance, supports et résistances, liquidité, sessions, annonces, gestion du risque) et répond **PRENDRE** ou **ÉVITER**, avec une note de confiance et ses raisons.
4. Seuls les trades **validés** arrivent sur Telegram : le graphique, puis le signal et l'analyse de Claude. Le bot suit ensuite ces trades et te signale chaque TP1, TP2, TP3 ou SL touché.
5. Le **vendredi soir**, tu reçois le **bilan de la semaine** : R gagnés, R perdus et net. Le bilan dit aussi ce qu'auraient donné les signaux que Claude a écartés, pour vérifier qu'il a eu raison de les rejeter.

Les signaux tombant à moins de 30 minutes d'une annonce USD à fort impact (CPI, NFP, FOMC…) sont bloqués automatiquement.

---

## Si tu as déjà installé la version précédente sur GitHub
1. Remplace **bot.py**, **config.json** et **requirements.txt** : **Add file → Upload files**, glisse les 3 fichiers, puis **Commit changes**. GitHub remplace les anciens.
2. Remplace le contenu de `.github/workflows/bot.yml` : clique sur le fichier, puis sur le ✏️ crayon, colle le nouveau contenu, puis **Commit changes**.
3. Ajoute la clé API de Claude (étape A ci-dessous).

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
| `"ai_min_confidence"` | confiance minimale (sur 10) pour qu'un trade validé te soit envoyé. 6 par défaut ; 7 ou 8 = plus sélectif |
| `"send_rejected"` | `true` = tu reçois aussi un court message pour les signaux rejetés, avec la raison |
| `"if_ai_fails"` | `"send"` = si Claude ne répond pas, le signal t'est envoyé quand même, avec un avertissement · `"skip"` = rien n'est envoyé |
| `"news_filter"` / `"news_block_minutes"` | bloque les signaux autour des annonces USD à fort impact (30 min par défaut) |
| `"timeframes"` | `["5m", "15m"]` |
| `"min_score"` | score minimum de l'indicateur avant analyse. À 3, Claude a plus de signaux à trier |
| `"account_size"`, `"risk_percent"` | servent au calcul du risque en $ et de la taille de position |

## Bon à savoir
- **Une seule position par unité de temps.** Quand Claude écarte un signal, le bot le suit quand même « à blanc » jusqu'à sa clôture, pour le bilan. Pendant ce temps, aucun nouveau signal n'est proposé sur cette unité de temps.
- **Le stop journalier (-3R)** ne compte que les trades qui t'ont réellement été envoyés.
- **Retards possibles.** GitHub lance le bot toutes les 5 minutes au mieux, avec parfois 5 à 20 minutes de retard. Un signal déjà terminé au moment de l'analyse n'est pas envoyé.
- **Prix.** Les prix viennent de Kraken PAXG/USD, ou de Binance XAUUSDT si Binance est accessible. Ils peuvent différer de quelques dollars de ton broker : fie-toi aux **distances en $**.
- **Claude peut se tromper.** Regarde le bilan : si les signaux écartés auraient rapporté plus que les signaux validés plusieurs semaines de suite, baisse `"ai_min_confidence"` ou désactive l'analyse.
- Ce n'est pas un conseil financier. Observe plusieurs semaines avant de trader en réel.
