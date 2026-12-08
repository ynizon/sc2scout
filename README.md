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
