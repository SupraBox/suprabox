# Licences de SupraBox

Les titulaires des droits sur les contributions originales de SupraBox accordent les licences suivantes. Les exceptions précises ci-dessous priment sur la règle générale.

| Périmètre | Licence |
|---|---|
| Core, interface web, tests et autres sources sans exception ci-dessous | [GPL-3.0-or-later](LICENSE), version 3 ou toute version ultérieure publiée par la Free Software Foundation |
| Bridge autonome, y compris le transport partagé | [Apache-2.0](LICENSES/Apache-2.0.txt) |
| Intégration Home Assistant et sa carte | [Apache-2.0](LICENSES/Apache-2.0.txt) |
| Documentation originale, dont README, guides et SECURITY.md | [CC BY 4.0](LICENSES/CC-BY-4.0.txt) |
| Logo, icônes de marque et identité graphique de SupraBox | Tous droits réservés |

## Limites des composants

La licence Apache-2.0 couvre le code du Bridge dans `relay/`, `static/display/`, `relay_linux.py`, `upnp.py`, `bridge_pair.py`, `bridge_audio.py`, `bridge_airplay.py`, `bridge_volume.py`, `bridge_display.py` et `native_display.py`. Elle couvre aussi le code de l’intégration dans `homeassistant/`. Les services côté serveur qui communiquent avec ces composants restent dans le Core. Une distribution partielle peut omettre certains de ces fichiers.

Pour réutiliser la documentation, créditer les contributeurs de SupraBox, indiquer la source et la licence, conserver les mentions applicables et signaler les modifications. Les exemples de code et de configuration des guides suivent la licence du composant concerné. Les textes de licence eux-mêmes conservent leurs propres conditions.

Les éléments de marque comprennent notamment `static/favicon.svg`, les fichiers `static/icon-*.png` et les icônes du dossier `brand/` de l’intégration. Les licences du code et de la documentation ne concèdent aucun droit distinct sur le nom ou le logo. Avant de redistribuer ces visuels, vérifier les autorisations nécessaires ou les remplacer. Cette réserve ne limite pas les droits sur le code de l’interface.

## Dépendances

Les bibliothèques et outils tiers gardent leurs propres licences. Le Core utilise notamment Mutagen et Unidecode sous GPL version 2 ou ultérieure. Pour redistribuer un binaire ou une image, vérifier aussi les licences des composants inclus, conserver leurs notices et fournir les sources correspondantes lorsque leur licence le demande.
