# Sécurité de SupraBox

## Signaler une vulnérabilité

Utilisez le formulaire privé **Report a vulnerability** de [SupraBox sur GitHub](https://github.com/SupraBox/suprabox/security/advisories/new). Indiquez la version, le composant touché, les conditions nécessaires et l’impact observé. Si vous joignez une reproduction, utilisez des données fictives et un environnement que vous contrôlez.

Gardez les détails sensibles dans le signalement privé. Retirez les jetons, les codes d’appairage, les adresses et chemins privés, les journaux bruts et les données de bibliothèque. Si le formulaire est indisponible, demandez un canal de contact privé dans une issue sans en détailler la raison technique.

## Périmètre

Le signalement peut couvrir le serveur, ses images et mises à jour distribuées, le Bridge Linux, Display et l’intégration Home Assistant. La version et, pour une image, le digest facilitent le triage. Si le problème affecte une dépendance, précisez comment SupraBox l’utilise.

L’équipe examine l’impact, convient avec vous du calendrier de divulgation et publie les informations nécessaires aux utilisateurs une fois le correctif disponible.

## Bêta 2 · Linux AMD64

Cette image Ubuntu 24.04 LTS est destinée à des essais en réseau privé. Utilisez des médias et des sauvegardes de provenance connue. Travaillez sur une copie, préservez les restrictions des trois profils et ne chargez pas de code natif tiers. N’activez pas RIST, JSON Patch, JSON Merge Patch ni la restauration d’ACL. Le serveur ne doit pas être exposé directement sur Internet.

Deux avis sont traités par les choix de construction et des tests sur l’image finale.

- [SQLite CVE-2026-159452](https://ubuntu.com/security/CVE-2026-159452) concerne FTS5. La bibliothèque est reconstruite depuis les sources Ubuntu avec FTS5 désactivé. Les bases externes qui nécessitent FTS5 sont incompatibles avec cette image.
- [cJSON CVE-2026-16554](https://security-tracker.debian.org/tracker/CVE-2026-16554) concerne les plateformes 32 bits. Seuls Linux AMD64 et des bibliothèques cJSON 64 bits sont couverts.

Cinq risques résiduels font l’objet d’une revue temporaire pour les profils Écoute, Organisation et Complet. Les composants concernés restent installés. Les contrôles vérifient les liaisons des outils audio. Ils ne démontrent pas l’absence de tout chemin d’appel possible.

- cJSON [29036](https://ubuntu.com/security/CVE-2026-29036), [67215](https://ubuntu.com/security/CVE-2026-67215) et [87933](https://ubuntu.com/security/CVE-2026-87933) concernent les utilitaires cJSON. Aucun lien direct ou indirect avec ces utilitaires n’a été observé pour les quatre exécutables audio examinés.
- cJSON [67216](https://ubuntu.com/security/CVE-2026-67216) concerne une comparaison que la bibliothèque RIST examinée n’importe pas.
- ACL [54369](https://ubuntu.com/security/CVE-2026-54369) concerne la gestion des permissions. Les flux examinés ne restaurent pas les ACL natives. Le serveur et le traitement audio fonctionnent sans privilèges.

La revue de l’équipe SupraBox expire le 7 janvier 2027 à 00 h 00 UTC. Chaque nouvelle image doit être contrôlée avec ses fichiers Compose et son inventaire. Toute évolution des composants ou des profils, publication d’un correctif ou exploitation signalée déclenche une nouvelle revue. Les résultats Trivy sont conservés sans exclusion pour ces avis.
