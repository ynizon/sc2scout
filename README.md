# SC2 Scout

Overlay pour StarCraft II : au chargement d'une partie, SC2 Scout affiche ton historique contre chaque joueur
(parties jouées, victoires/défaites, durée moyenne, part de parties courtes / rush probable) et signale les
joueurs reportés comme tricheurs ou griefers sur [SC2Pulse](https://sc2pulse.nephest.com).

Il propose aussi un coach vocal de build orders (builds issus de [Spawning Tool](https://lotv.spawningtool.com)).

## Fonctionnalités

- Indexation automatique de tes replays (`Documents/StarCraft II/Accounts/.../Replays/Multiplayer`)
- Détection des joueurs de la partie en cours via l'API locale du client SC2 (`http://localhost:6119/game`), sans OCR
- Overlay toujours au premier plan, qui se ferme seul après 90 s de jeu (ou d'un clic)
- Recherche manuelle d'un joueur avec autocomplétion
- Signalements SC2Pulse (tricheurs / griefers), mis en cache et rafraîchis toutes les 6 h
- Build orders Spawning Tool avec annonce vocale des étapes (favoris accessibles après connexion)
- Option pour lancer StarCraft II au démarrage de SC2 Scout
- Adversaires au pseudo « code-barres » (`iiiiiiii`) : avertissement quand plusieurs comptes portent le même nom, historique filtré sur la race jouée
- Mise à jour automatique : l'exe télécharge la dernière release GitHub et redémarre (jamais pendant une partie)
- MMR 1v1 de chaque adversaire (SC2Pulse), avec badge **joueur pro** et alerte **smurf / compte en chute**
  quand son meilleur MMR dépasse largement l'actuel
- **Ouvertures habituelles** de l'adversaire contre toi (Hatch first, Proxy 2 rax, Gate expand · Stargate…),
  détectées dans les 4:30 premières minutes de tes replays
- Demande de ressources aux alliés (option désactivée par défaut) : la touche `-` demande 500 de minerai et `+`
  250 de gaz via le panneau d'échange (double flèche en haut à droite). Montants et valeur d'un clic modifiables
  dans *Réglages*. En équipe, ces touches ne règlent plus la vitesse du jeu.
  C'est une macro : son usage est à tes risques vis-à-vis des règles de Blizzard
- Bilan du jour (depuis 5 h) : victoires / défaites et évolution du MMR dans ton mode le plus joué

## Installation (exécutable Windows — recommandé)

1. Télécharge **`SC2 Scout.exe`** depuis la page [Releases](https://github.com/ynizon/sc2scout/releases/latest).
   - `SC2 Scout (debug).exe` est la même application avec une console, utile pour diagnostiquer un problème.
2. Place l'exe dans un dossier de ton choix (ex. `C:\Jeux\SC2 Scout\`) et lance-le.
3. Au premier lancement, indique le dossier de tes replays (n'importe quel niveau convient :
   `Documents`, `StarCraft II`, `Accounts`…). Le choix est enregistré dans `config.json`.

> Windows SmartScreen peut avertir que l'exe n'est pas signé : « Informations complémentaires » → « Exécuter quand même ».

## Installation depuis les sources

Prérequis : Windows, [Python 3.12+](https://www.python.org/downloads/) (avec Tkinter, inclus par défaut).

```bat
git clone https://github.com/ynizon/sc2scout.git
cd sc2scout
pip install sc2reader
python sc2_scout.py
```

### Construire les exécutables

```bat
pip install pyinstaller sc2reader
build.bat
```

Les exes sont générés dans `dist\` : `SC2 Scout.exe` (fenêtré) et `SC2 Scout (debug).exe` (avec console).

### Publier une version

Les exes sont construits par GitHub Actions (`.github/workflows/release.yml`) à chaque tag `vX.Y.Z` poussé.

1. Incrémente `VERSION` dans `sc2_scout.py` (les exes installés ne se mettent à jour que si le tag est plus récent).
2. Lance `publish.bat` (prérequis : [GitHub CLI](https://cli.github.com/) connecté, `gh auth login`) :

```bat
publish.bat -Message "MMR 1v1 des adversaires"
```

Le script commit et pousse sur `main`, crée le tag annoté `vX.Y.Z` (son message sert de notes de version : par défaut
les messages de commit depuis la release précédente, ou `-Notes "…"` / `-NotesFile notes.md`), le pousse, puis
suit la construction sur GitHub jusqu'à la création de la release (`-NoWait` pour ne pas attendre).
Une release peut aussi être reconstruite depuis l'onglet *Actions* (« Run workflow » avec le tag).

## Configuration de StarCraft II

Pour voir l'overlay par-dessus le jeu, SC2 doit être en mode **Plein écran (fenêtré)** :
*Options > Graphismes > Mode d'affichage*.

## Fichiers créés

Les données sont stockées à côté de l'exe (ou du script). Si ce dossier n'est pas accessible en écriture
(ex. `Program Files`), elles vont dans `%LOCALAPPDATA%\SC2 Scout`.

| Fichier | Contenu |
|---|---|
| `config.json` | Réglages (dossier des replays, options) |
| `sc2_scout.db` | Base SQLite des replays indexés |
| `sc2pulse_reports.json` | Cache des signalements SC2Pulse |
| `spawningtool_session.json` | Session Spawning Tool (le mot de passe n'est pas enregistré) |
| `sc2_scout.log` | Journal |
| `lobby_debug\` | Copies des fichiers de lobby SC2 (diagnostic des BattleTags) |

Pour repartir de zéro, supprime ces fichiers (l'index des replays sera reconstruit).
