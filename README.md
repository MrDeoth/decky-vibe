# Vibe CLI pour Decky Loader

Plugin Decky Loader pour utiliser [Mistral Vibe CLI](https://github.com/mistralai/mistral-vibe) depuis le mode Gaming du Steam Deck. Il fournit une conversation simple, la reprise de session, l’arrêt d’une requête, un budget maximal et des limites de temps.

Ce plugin n’embarque pas un terminal interactif complet. Il utilise le mode programmatique `vibe --prompt ... --output json`, adapté aux appels depuis Decky.

## Prérequis

- Steam Deck avec Decky Loader installé.
- Python 3.11 ou plus récent pour le backend.
- Vibe CLI installé pour l’utilisateur `deck` et accessible avec `vibe --version`.
- Une authentification Vibe déjà configurée.

En mode Bureau, dans un terminal de l’utilisateur `deck`:

```bash
vibe --version
vibe --setup
```

Si `vibe` n’est pas dans le PATH du service Decky, renseignez son chemin absolu dans les paramètres du plugin, par exemple `/home/deck/.local/bin/vibe`.

## Compilation

Node.js 16.14+ et pnpm 9+ sont nécessaires sur la machine de build:

```bash
pnpm install --frozen-lockfile
pnpm check
pnpm build
```

`pnpm check` lance le typage TypeScript, les tests Python et le build Rollup. Les tests utilisent un faux executable Vibe: ils ne contactent pas Mistral et ne consomment aucun crédit API.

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

1. Ouvrez **Paramètres**.
2. Vérifiez le chemin de Vibe CLI et le dossier de travail.
3. Laissez **Outils autorisés** vide pour désactiver tous les outils.
4. Enregistrez, puis envoyez un message.

## Fonctionnement

- **Conversation**: historique local des 100 derniers messages et réponses Vibe en JSON.
- **Reprendre la session**: réutilise l’identifiant de session Vibe détecté. Si cet identifiant est indisponible mais qu’un historique existe, Vibe reprend la dernière session du même dossier de travail.
- **Nouvelle session**: efface l’historique du plugin et détache la session courante. Les journaux dans `~/.vibe/logs/session` ne sont pas supprimés.
- **Arrêter**: termine le groupe de processus créé pour la requête.
- **Tours maximum**, **budget maximum** et **délai maximum**: limites appliquées à chaque requête.
- **Revérifier Vibe CLI**: recharge la version et la disponibilité de l’executable sans appeler l’API Mistral.

La détection de session utilise les fichiers `meta.json` de Vibe. Elle nécessite la journalisation des sessions Vibe et ne fonctionne pas si elle est désactivée.

## Sécurité et confidentialité

Le mode programmatique de Vibe **auto-approuve les outils activés**.

- Le champ **Outils autorisés** est vide par défaut. Le backend transmet alors un motif qui ne correspond à aucun outil.
- `read_file, grep` autorise uniquement les outils de lecture correspondants.
- `bash*`, les outils d’écriture ou l’absence de filtre peuvent modifier le système. Ne les activez que si vous comprenez les commandes que Vibe peut exécuter.
- **Faire confiance au dossier** ajoute `--trust` et peut charger la configuration du projet. Ne l’activez que pour du code de confiance.
- Le budget maximal limite chaque requête, pas la dépense totale. Chaque envoi peut consommer des crédits API.
- L’historique et les réglages sont stockés dans le dossier de réglages Decky avec des permissions `0600`. L’historique n’est **pas chiffré**.
- Le message est transmis directement comme argument au processus Vibe, sans shell. Il peut donc être visible dans la liste des processus locaux pendant l’exécution.
- Le plugin ne demande pas les flags root Decky.

Pour une session interactive avec approbation manuelle des outils, utilisez Vibe CLI dans un terminal en mode Bureau.

## Développement

Structure principale:

- `main.py`: backend Decky, validation, persistance, processus Vibe et sessions.
- `src/index.tsx`: interface React/Decky utilisable au gamepad.
- `tests/test_main.py`: tests unitaires et tests asynchrones avec faux CLI.
- `plugin.json`: métadonnées du plugin.

Commandes utiles:

```bash
pnpm typecheck
pnpm test
pnpm build
```
