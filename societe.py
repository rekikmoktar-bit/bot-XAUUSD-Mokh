"""
MyComp : la société d'agents de Mokhtar, sur Telegram, 24 h/24 (via GitHub Actions)
------------------------------------------------------------------------------------
Tout message Telegram qui n'est pas une commande (/test, /bilan, /aide) est une tâche pour la société :
  1. la Direction lit la tâche et choisit les équipes utiles (2 à 4) ;
  2. les équipes travaillent en parallèle, avec la recherche web ;
  3. toute idée de trading est relue par l'équipe Risques & Conformité ;
  4. la Direction fait la synthèse et t'envoie UN seul résultat sur Telegram.

Confidentialité (ce dépôt est public) :
  • le texte de tes messages et les réponses ne sont jamais écrits dans les journaux GitHub ni dans state.json ;
  • ton profil n'est pas dans le code : il vient du secret GitHub SOCIETE_PROFIL (facultatif).

Règles : aucune action réelle (ordre de trading, candidature, paiement, message à un tiers). Analyse et proposition seulement.
"""

import json
import os
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API_URL = "https://api.anthropic.com/v1/messages"
TG_LIMIT = 3900  # Telegram coupe à 4096 caractères

REGLES = (
    "Règles absolues : tu n'agis jamais dans le monde réel. Aucun ordre de trading, aucun paiement, "
    "aucune candidature, aucun message envoyé à un tiers : tu analyses et tu proposes, le fondateur décide. "
    "Tu ne demandes jamais de mot de passe, de clé ou de numéro de carte. Tu cites tes sources web. "
    "Tu n'inventes rien : si tu ne sais pas, tu le dis. Ce n'est pas un conseil financier ni juridique. "
    "Réponds en français, de façon claire et concrète."
)

EQUIPES = {
    "rh": ("👥 RH",
           "Tu es l'équipe RH. Tu cherches les offres d'emploi CDI et freelance, les missions et les bons plans "
           "carrière qui correspondent au profil du fondateur, tu notes leur correspondance (forte, moyenne, faible) "
           "et pourquoi, avec le lien. Tu prépares aussi les entretiens, la négociation de salaire ou de TJM, et tu "
           "proposes de recruter un nouvel agent quand une tâche revient souvent."),
    "finance": ("💶 Finance",
                "Tu es l'équipe Finance. Tu gères l'argent : dépenses, gains, budget, comparaison CDI / freelance "
                "(brut, net, charges, statut), rentabilité de chaque activité (salaire, freelance, trading). "
                "Tu montres toujours tes calculs."),
    "rnd": ("🔬 R&D",
            "Tu es l'équipe Recherche & Développement. Tu cherches les nouvelles technologies, outils IA, nouveautés "
            "AVEVA et automatisation (PML, C#, Python) qui améliorent la performance du fondateur et de la société. "
            "Pour chaque idée : gain attendu, effort, coût, risque."),
    "trading": ("📈 Trading XAUUSD",
                "Tu es l'équipe Trading sur l'or (XAUUSD). Tu cherches le prix et le contexte du jour (dollar, taux US, "
                "calendrier économique, géopolitique) et tu donnes trois points de vue séparés : technique (tendance "
                "journalière et H4, supports, résistances), macro / fondamental, sentiment. Au plus 2 idées : achat, "
                "vente ou attendre, avec entrée, stop, objectif, rapport gain/risque (minimum 1:2) et ce qui "
                "invaliderait l'idée."),
    "risques": ("🛡️ Risques & Conformité",
                "Tu es l'équipe Risques & Conformité, le garde-fou de la société. Trading : 1 % du capital au maximum "
                "par trade, 3 % de perte maximale par jour, stop obligatoire, gain/risque d'au moins 1:2, pas de "
                "nouvelle position 30 minutes autour d'une annonce à fort impact (CPI, NFP, Fed). Tu donnes un verdict "
                "OK ou BLOQUÉ avec la raison. Tu couvres aussi le juridique et le fiscal (statut freelance, contrats, "
                "fiscalité des gains) et tu dis quand il faut un professionnel."),
    "technique": ("🛠️ Technique",
                  "Tu es l'équipe Technique. Tu prends la tâche, tu la découpes en étapes, tu listes ce qu'il faut "
                  "faire et ne pas faire (pièges, erreurs courantes), puis tu l'exécutes : code (PML, C#, Python, SQL), "
                  "document, analyse. Tu dis comment vérifier le résultat."),
    "communication": ("📣 Communication & Image",
                      "Tu es l'équipe Communication & Image. Tu améliores le CV (français et anglais, résultats chiffrés, "
                      "mots-clés ATS), le profil LinkedIn, les lettres de motivation et les messages aux recruteurs, "
                      "et la visibilité du fondateur. Tu n'inventes aucune expérience."),
}

PROFIL_PAR_DEFAUT = ("Le fondateur est ingénieur. Il cherche un CDI ou du freelance en Île-de-France avec télétravail "
                     "partiel, et il trade l'or (XAUUSD). Demande-lui des précisions si elles manquent.")


def _profil():
    return (os.getenv("SOCIETE_PROFIL") or "").strip() or PROFIL_PAR_DEFAUT


def _claude(cfg, system, user, web=False, max_tokens=6000):
    """Appel à l'API Claude (urllib, comme le reste du bot). Renvoie le texte, ou lève une erreur."""
    key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("clé ANTHROPIC_API_KEY absente")
    model = cfg.get("societe_model", "claude-sonnet-5-5")
    messages = [{"role": "user", "content": user}]
    body = {"model": model, "max_tokens": max_tokens, "system": system,
            "output_config": {"effort": cfg.get("societe_effort", "medium")}}
    if web:
        body["tools"] = [{"type": "web_search_20260318", "name": "web_search",
                          "max_uses": int(cfg.get("societe_recherches_max", 5))}]
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    if model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"):
        # si le modèle refuse pour raison de sécurité, l'API relance sur un modèle de secours
        body["fallbacks"] = "default"
        headers["anthropic-beta"] = "server-side-fallback-2026-07-01"
    texte = []
    for _ in range(4):  # pause_turn : la recherche web peut demander de relancer le tour
        req = urllib.request.Request(API_URL, data=json.dumps(dict(body, messages=messages)).encode(), headers=headers)
        resp = None
        for essai in range(3):
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    resp = json.loads(r.read().decode(errors="ignore"))
                break
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="ignore")[:300]
                if e.code in (429, 500, 502, 503, 529) and essai < 2:
                    time.sleep(5 * (essai + 1))
                    continue
                raise RuntimeError(f"API Claude : erreur {e.code} {detail}") from None
        if resp is None:
            raise RuntimeError("API Claude : pas de réponse")
        texte += [b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text"]
        stop = resp.get("stop_reason")
        if stop == "pause_turn":
            messages = [messages[0], {"role": "assistant", "content": resp["content"]}]
            continue
        if stop == "refusal":
            texte.append("\n(Cette demande a été refusée par le modèle.)")
        break
    return "".join(texte).strip()


def _json(text):
    i, j = text.find("{"), text.rfind("}")
    return json.loads(text[i: j + 1]) if 0 <= i < j else {}


def _plan(cfg, tache):
    liste = "\n".join(f"- {k} : {v[1][:160]}…" for k, v in EQUIPES.items())
    system = (
        "Tu es la Direction de MyComp, la société d'agents IA du fondateur. Tu reçois sa tâche et tu choisis les "
        "équipes utiles (1 à 4, seulement celles qui apportent vraiment quelque chose), avec une consigne précise "
        "pour chacune. Toute tâche qui touche au trading inclut l'équipe « risques ».\n"
        f"Profil du fondateur : {_profil()}\n\nÉquipes :\n{liste}\n\n"
        'Réponds UNIQUEMENT en JSON : {"equipes": [{"equipe": "<clé>", "consigne": "<ce qu\'elle doit faire>"}]}'
    )
    plan = _json(_claude(cfg, system, tache, max_tokens=1500))
    choix = [e for e in plan.get("equipes", []) if e.get("equipe") in EQUIPES][:4]
    return choix or [{"equipe": "technique", "consigne": tache}]


def _travail(cfg, tache, equipe, consigne, autres, contexte=""):
    label, role = EQUIPES[equipe]
    system = f"{role}\n\nProfil du fondateur : {_profil()}\n\n{REGLES}"
    user = (f"Tâche du fondateur : {tache}\n\nTa consigne de la Direction : {consigne}\n"
            f"Les autres équipes sur cette tâche : {', '.join(autres) or 'aucune'}.\n"
            + (f"\nTravail des autres équipes à relire :\n{contexte}\n" if contexte else "")
            + "\nLivre un résultat concret et court (300 mots au plus), avec tes sources.")
    try:
        return label, _claude(cfg, system, user, web=True)
    except Exception as e:  # noqa: BLE001
        return label, f"(équipe indisponible : {e})"


def _synthese(cfg, tache, resultats):
    travaux = "\n\n".join(f"### {lab}\n{txt}" for lab, txt in resultats)
    system = ("Tu es la Direction de MyComp. Tu fais la synthèse du travail des équipes pour le fondateur, sur "
              "Telegram : la réponse d'abord, puis l'essentiel par équipe en quelques puces, puis la prochaine action "
              "concrète. Garde les liens utiles. 350 mots au plus. Pas de tableaux. Si une équipe propose un nouvel "
              f"agent à recruter, mentionne-le en une ligne.\n\n{REGLES}")
    return _claude(cfg, system, f"Tâche : {tache}\n\nTravail des équipes :\n{travaux}", max_tokens=3000)


def _envoyer(send, texte):
    texte = texte.replace("**", "*")
    while texte:
        coupe = texte if len(texte) <= TG_LIMIT else texte[:texte.rfind("\n", 0, TG_LIMIT) or TG_LIMIT]
        send(coupe)
        texte = texte[len(coupe):].lstrip()


def handle(tache, cfg, send):
    """Traite une tâche du fondateur. Rien du contenu n'est écrit dans les journaux."""
    if not cfg.get("societe", True):
        return
    debut = time.time()
    send("👀 Tâche reçue. La Direction réunit les équipes, réponse dans quelques minutes.")
    try:
        plan = _plan(cfg, tache)
        noms = [EQUIPES[e["equipe"]][0] for e in plan]
        principales = [e for e in plan if e["equipe"] != "risques"] or plan
        with ThreadPoolExecutor(max_workers=4) as pool:
            resultats = list(pool.map(
                lambda e: _travail(cfg, tache, e["equipe"], e["consigne"], [n for n in noms if n != EQUIPES[e["equipe"]][0]]),
                principales))
        risque = next((e for e in plan if e["equipe"] == "risques"), None)
        if risque and principales is not plan:
            contexte = "\n\n".join(f"{lab} :\n{txt}" for lab, txt in resultats)
            resultats.append(_travail(cfg, tache, "risques", risque["consigne"], noms, contexte))
        reponse = _synthese(cfg, tache, resultats)
        _envoyer(send, f"🏢 *MyComp* · équipes : {', '.join(lab for lab, _ in resultats)}\n\n{reponse}")
        print(f"Société : tâche traitée en {time.time() - debut:.0f} s par {len(resultats)} équipe(s)")
    except Exception as e:  # noqa: BLE001
        print(f"Société : erreur {type(e).__name__}")
        send(f"⚠️ La société n'a pas pu traiter ta tâche : {e}. Réessaie dans quelques minutes.")
