# Relais sunagitsunedt.com → Discord avec GitHub (gratuit)

Toutes les 30 minutes environ, GitHub ouvre le site dans un navigateur et poste sur ton salon Discord tout ce qui est nouveau sur :

| Page | Ce qui est posté |
|---|---|
| **/News** | 📰 chaque nouvelle actu du jeu (transferts, events, updates, maintenance, shop…) |
| **/Events** | 🏆 chaque nouvel event (en cours ou à venir), avec dates de début et de fin en heure de Paris |
| **/Units** | 🆕 les nouveaux persos · 🔧 les persos retravaillés (filtre « Reworked ») · 🔜 les persos « Coming Soon » |

## Installation (dans ton dépôt `sunagitsu-discord-news`)
1. **Ajouter le script** : sur la page du dépôt → **Add file → Upload files** → envoie `sunagitsune.py` → **Commit changes**.
2. **Ajouter le workflow** : **Add file → Create new file**, nom exact :
   `.github/workflows/sunagitsune.yml`
   Colle le contenu de `sunagitsune.yml` → **Commit changes**.
3. **Ajouter le webhook en secret** :
   https://github.com/bouazizyassin-maker/sunagitsu-discord-news/settings/secrets/actions
   → **New repository secret** → Name : `DISCORD_WEBHOOK_URL` → Secret : l'URL du webhook → **Add secret**.
4. **Lancer** : onglet **Actions** → **Relais Sunagitsune vers Discord** → **Run workflow**.

## Ce qui se passe
- Le **premier lancement** n'envoie rien : il mémorise tout ce qui est déjà sur le site (sinon ton salon recevrait des centaines de messages).
- Ensuite, seules les **nouveautés** sont postées.
- Pour vérifier : onglet **Actions** → clique sur un lancement → étape `python sunagitsune.py`.
  Tu dois voir des lignes comme `[news] 130 élément(s) trouvé(s)`, `[events] 7 …`, `[units] 42 …`, `[reworks] 42 …`, `[coming] 13 …`.
  Si une section affiche `0`, envoie-moi une capture.

## Choisir ce qui est posté
En haut de `sunagitsune.py` (bouton ✏️ sur GitHub pour le modifier) :
- `POST_NEWS`, `POST_EVENTS`, `POST_NEW_UNITS`, `POST_REWORKS`, `POST_COMING_SOON` : mets `False` pour couper une catégorie.
- `SKIP_NEWS_CATEGORIES = {"Shop", "Maintenance"}` : pour ignorer certains types d'actus.
