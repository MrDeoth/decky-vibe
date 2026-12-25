# Vibe CLI pour Decky Loader

Plugin Decky Loader pour utiliser [Mistral Vibe CLI](https://github.com/mistralai/mistral-vibe) depuis le mode Gaming du Steam Deck. Il fournit une conversation, des routines réutilisables, la reprise de session, l’arrêt d’une requête, un budget maximal et des limites de temps.

Ce plugin n’embarque pas un terminal interactif complet. Il utilise le mode programmatique `vibe --prompt ... --output json`, adapté aux appels depuis Decky.

## Prérequis

- Steam Deck avec Decky Loader installé.
- Python 3.11 ou plus récent pour le backend.
- Vibe CLI installé pour l’utilisateur `deck` et accessible avec `vibe --version`.
- Une connexion Mistral ou un autre provider Vibe configuré.

Vérifiez l’installation en mode Bureau, dans un terminal de l’utilisateur `deck`:

```bash
vibe --version
```

Si `vibe` n’est pas dans le PATH du service Decky, renseignez son chemin absolu dans les paramètres du plugin, par exemple `/home/deck/.local/bin/vibe`.

## Connexion Mistral

Si aucune clé `MISTRAL_API_KEY` n’est détectée, le panneau **Connexion Mistral** affiche **Se connecter avec Mistral**.

1. Cliquez sur le bouton pour ouvrir la page de connexion dans le navigateur Steam.
2. Terminez l’authentification Mistral puis revenez dans Decky.
3. Le backend échange le jeton avec PKCE et écrit la clé dans `~/.vibe/.env` avec des permissions `0600`.

La clé, le verifier PKCE et le jeton d’échange ne sont jamais envoyés au frontend ni inclus dans les événements Decky. Seules les URLs HTTPS de `console.mistral.ai` sont acceptées et les redirections HTTP sont refusées. La connexion peut être annulée depuis le plugin.

La détection indique qu’une clé est **configurée**, pas qu’elle a été validée par un appel API. Vous pouvez toujours utiliser `vibe --setup` dans un terminal en mode Bureau ou configurer un autre provider Vibe manuellement.

## Compilation

Node.js 16.14+ et pnpm 9+ sont nécessaires sur la machine de build:

```bash
pnpm install --frozen-lockfile
pnpm check
pnpm build
```

`pnpm check` lance le typage TypeScript, les tests Python et le build Rollup. Les tests utilisent un faux executable Vibe et de fausses réponses HTTP: ils ne contactent ni Mistral ni l’API de facturation.

## Installation manuelle sur le Steam Deck

Depuis la racine du dépôt, après avoir compilé le frontend:

```bash
plugin_dir="$HOME/homebrew/plugins/decky-vibe"
mkdir -p "$plugin_dir"
cp main.py package.json plugin.json README.md LICENSE "$plugin_dir/"
cp -r dist "$plugin_dir/"
sudo systemctl restart plugin_loader
```

Ouvrez ensuite le menu Decky en mode Gaming et sélectionnez **Vibe CLI**.

Au premier lancement:

1. Connectez-vous avec Mistral si le panneau de connexion le demande.
2. Ouvrez **Paramètres** et vérifiez le chemin de Vibe CLI et le dossier de travail.
3. Choisissez un réglage type ou laissez **Outils autorisés** vide.
4. Enregistrez, puis envoyez un message ou créez une routine.

## Réglages types

Les préréglages modifient le brouillon affiché; ils ne sont appliqués qu’après **Enregistrer**:

- **Discussion**: aucun outil et aucune confiance au dossier.
- **Lecture seule**: `read_file, grep`, sans commande shell.
- **Maintenance**: `read_file, grep, bash*` et confiance au dossier. Ce préréglage permet des commandes auto-approuvées et doit être utilisé uniquement sur du code de confiance.

## Routines

Une routine contient:

- un nom et un prompt multi-lignes;
- son dossier de travail, ses outils, sa limite de tours, son budget et son délai;
- une option pour reprendre sa propre session Vibe.

Créez-la depuis **Routines > Nouvelle routine**. Vous pouvez appliquer un réglage type, modifier chaque champ puis enregistrer. **Exécuter** ouvre toujours une confirmation avec le prompt et les réglages avant le démarrage.

Les routines ont un `sessionId` séparé de la conversation principale. Leur exécution n’efface pas la conversation et ne change pas sa session. Les messages de routine restent visibles dans l’historique local avec leur nom, mais ne sont pas injectés dans le contexte de la session principale. La suppression d’une routine ne supprime ni son historique local ni les journaux Vibe.

Exemple de routine de maintenance à adapter à votre projet:

```text
Dans le dossier courant, inspecte les instructions du dépôt et l’état Git.
Mets à jour les dépendances sans modifier les fichiers de verrouillage si une commande plus sûre existe.
Exécute les tests pertinents, résume les changements et ne pousse aucun commit.
```

Cet exemple ne doit être utilisé qu’après avoir vérifié les outils autorisés et les commandes que Vibe pourra exécuter.

## Fonctionnement

- **Conversation**: historique local des 100 derniers messages et réponses Vibe en JSON.
- **Reprendre la session**: réutilise l’identifiant de session Vibe détecté. Si cet identifiant est indisponible mais qu’un historique existe, Vibe reprend la dernière session du même dossier de travail.
- **Nouvelle session**: efface l’historique de conversation et détache la session courante, sans supprimer les routines.
- **Arrêter**: termine le groupe de processus créé pour la requête.
- **Tours maximum**, **budget maximum** et **délai maximum**: limites appliquées à chaque requête.
- **Revérifier Vibe CLI**: recharge la version, la disponibilité de l’executable et l’état de la clé sans appeler l’API Mistral.

La détection de session utilise les fichiers `meta.json` de Vibe. Elle nécessite la journalisation des sessions Vibe et ne fonctionne pas si elle est désactivée.

## Sécurité et confidentialité

Le mode programmatique de Vibe **auto-approuve les outils activés**.

- Le champ **Outils autorisés** est vide par défaut. Le backend transmet alors un motif qui ne correspond à aucun outil.
- `read_file, grep` autorise uniquement les outils de lecture correspondants.
- `bash*`, les outils d’écriture ou l’absence de filtre peuvent modifier le système. Ne les activez que si vous comprenez les commandes que Vibe peut exécuter.
- **Faire confiance au dossier** ajoute `--trust` et peut charger la configuration du projet. Ne l’activez que pour du code de confiance.
- Chaque routine est confirmée manuellement avant exécution, y compris lorsqu’elle ne contient aucun outil.
- Le budget maximal limite chaque requête, pas la dépense totale. Chaque envoi peut consommer des crédits API.
- L’historique, les réglages et les routines sont stockés dans le dossier de réglages Decky avec des permissions `0600`. Ces données ne sont **pas chiffrées**.
- La clé Mistral est écrite dans `~/.vibe/.env` avec des permissions `0600`; elle ne doit pas être collée dans le chat ou dans une routine.
- Le message est transmis directement comme argument au processus Vibe, sans shell. Il peut donc être visible dans la liste des processus locaux pendant l’exécution.
- Le plugin ne demande pas les flags root Decky et n’ouvre aucun service réseau local ou public.

Pour une session interactive avec approbation manuelle des outils, utilisez Vibe CLI dans un terminal en mode Bureau.

## Développement

Structure principale:

- `main.py`: backend Decky, authentification PKCE, validation, persistance, processus Vibe, sessions et routines.
- `src/index.tsx`: interface React/Decky utilisable au gamepad.
- `tests/test_main.py`: tests unitaires et asynchrones avec faux CLI et fausses réponses HTTP.
- `plugin.json`: métadonnées du plugin.

Commandes utiles:

```bash
pnpm typecheck
pnpm test
pnpm build
```
