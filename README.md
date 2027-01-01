# SupraBox · 1.4.4-beta.1

Importe un album FLAC, vérifie ses tags et prépare une copie d’écoute pour ta bibliothèque. Tu peux aussi écouter tes albums dans le navigateur et créer des playlists. Jellyfin et Ollama sont facultatifs.

**Préversion source pour Linux AMD64.** L’image officielle reste en attente de validation de sécurité. Tu peux [tester les sources](#tester-les-sources) hors réseau après construction. Les commandes de téléchargement ci-dessous seront utilisables après publication de la [préversion et de son image](https://github.com/SupraBox/suprabox/releases). Pour un premier essai, travaille sur une copie de ta collection, en réseau privé.

## Démarrage rapide

Choisis un seul fichier. **Complet** est le choix conseillé pour importer et retaguer.

| Profil | Ce que tu peux faire | Archives et bibliothèque |
|---|---|---|
| [Complet](deploy/compose.complet.yaml) | Importer des FLAC, corriger les tags, organiser, convertir et écouter | Lecture et écriture |
| [Organisation](deploy/compose.organisation.yaml) | Retaguer, réorganiser et vérifier une collection existante, sans import ni conversion | Lecture et écriture |
| [Écoute](deploy/compose.ecoute.yaml) | Explorer les albums, écouter et créer des playlists | Lecture seule |

### Docker Compose

Depuis un répertoire vide, télécharge le profil souhaité. Les commandes suivantes utilisent le profil Complet. Utilise un compte Linux non root qui a accès à Docker.

```sh
mkdir -p data/inbox data/archive data/library data/state
curl -fL https://github.com/SupraBox/suprabox/releases/download/v1.4.4-beta.1/compose.complet.yaml -o compose.yaml
umask 077
printf 'PUID=%s\nPGID=%s\nSUPRABOX_PASSWORD=%s\n' "$(id -u)" "$(id -g)" "$(openssl rand -hex 24)" > .env
docker compose config --quiet && docker compose up -d
docker compose ps -a
```

Ouvre [SupraBox](http://127.0.0.1:8787/) sur le serveur et connecte-toi avec **admin** et le mot de passe généré dans `.env`. Conserve ce fichier en lieu sûr. Recréer le fichier ne change pas le mot de passe d’un compte existant. Les services `init-state` et `init-jobs` doivent se terminer avec le code 0.

Si tu utilises déjà un dossier de configuration, copie le fichier de profil à côté de ton `compose.yaml`. Avec Docker Compose 2.20 ou ultérieur, voici le fichier minimal qui reprend le profil complet, y compris le traitement audio isolé.

```yaml
include:
  - ./compose.complet.yaml
```

### Portainer

Dans **Stacks → Add stack → Web editor**, colle le contenu du profil choisi. Indique dans les variables de la stack un mot de passe initial unique d’au moins 16 caractères, les identifiants numériques non nuls du compte Linux et quatre chemins absolus distincts du serveur Docker. Crée les dossiers avant le déploiement.

```dotenv
PUID=1000
PGID=1000
INBOX_PATH=/srv/suprabox/inbox
ARCHIVE_PATH=/srv/suprabox/archive
LIBRARY_PATH=/srv/suprabox/library
STATE_PATH=/srv/suprabox/state
```

Ajoute `SUPRABOX_PASSWORD` séparément. Le service écoute sur la boucle locale du serveur. Pour un serveur distant, utilise un proxy HTTPS ou un tunnel SSH vers le port 8787. Le registre public ne nécessite pas de jeton personnel.

## Premier album

1. Dans l’assistant, confirme **Complet** puis vérifie les accès dans **Paramètres → Stockage**. Le compte du service doit pouvoir écrire dans `archive`, `library` et `state`. L’initialisation automatique ne modifie aucun fichier musical.
2. Sur l’hôte, place un ZIP complet de FLAC identifiés dans `data/inbox`. Le serveur lit l’entrée sans y écrire. Cette protection conserve tes dépôts et désactive l’envoi depuis le navigateur.
3. Dans **Traitement**, examine les correspondances, les tags et la destination. Choisis **Publier** après vérification. La publication automatique et la suppression de l’original sont désactivées.
4. Vérifie les FLAC dans `data/archive` et les copies d’écoute dans `data/library`. Pour une collection déjà en place, indique les chemins dans `.env` puis lance l’indexation depuis l’assistant.

Le profil initial s’applique uniquement à un état vierge. Pour changer ensuite, adapte les accès Docker et le profil dans **Paramètres → Général**. Changer les droits d’un montage nécessite de recréer les services. Le worker audio isolé n’a ni réseau ni montage direct de la bibliothèque. Le serveur traite encore certaines opérations sur les médias. Utilise des fichiers de confiance.

## Mises à jour et sauvegarde

Le fichier de chaque préversion fixe sa version. L’alias `beta` suit les essais, `latest` reste réservé au stable. Le choix du canal dans SupraBox consulte un catalogue local lorsqu’il est disponible. L’application n’installe pas elle-même une version.

Avant une mise à jour, attends la fin des écritures, arrête les services et sauvegarde les médias, la configuration, tout `/state` et, si tu l’as séparé, `/bulk`. Conserve la clé `connections.key` séparément en lieu sûr. Remplace le profil par celui de la version choisie en conservant les chemins et identifiants, puis relance Docker Compose. Si une migration rend le retour arrière nécessaire, restaure ensemble l’ancienne image et les données sauvegardées. Ne partage jamais un même état entre deux instances.

[Signaler une vulnérabilité](SECURITY.md)

## Confidentialité

Selon les fonctions activées, les recherches peuvent transmettre des métadonnées musicales à MusicBrainz ou ListenBrainz, des empreintes audio à AcoustID et des identifiants de parution à Cover Art Archive. Si tu configures Ollama, les demandes de playlists et leur contexte sont traités par le serveur choisi. Vérifie sa destination avant utilisation.

Le navigateur peut contacter un hébergeur de pochettes ou GitHub lors de la consultation d’une extension. Les liens de recherche externe ouvrent le service choisi avec les termes de la recherche.

## Tester les sources

Depuis la racine des sources, Docker télécharge les dépendances pendant la construction. Lance ensuite la suite isolée sans monter ta bibliothèque.

```sh
docker build --platform linux/amd64 --target tests -t suprabox-tests:beta .
docker run --rm --platform linux/amd64 --network none suprabox-tests:beta
```

Le test facultatif `test_mb.py` interroge MusicBrainz avec un identifiant de parution. Il est exclu de cette suite. Les contrôles qui dépendent de mpv ou pygame peuvent être ignorés si ces outils sont absents.

## Licences

Le Core est distribué sous GPLv3 ou ultérieure. Consulte la [répartition des licences](LICENSING.md) pour le Bridge, Home Assistant, la documentation et les éléments de marque.
