# trading-engine

# Exchange FIX 4.4

Python 3.11+ sous Linux, bibliothèque standard. Extraire le dossier dans un répertoire séparé. La copie du moteur correspond au fichier matching_engine_part2.py. Le trader de référence est trader_simplified_multi.py. Le module trader_fix importe ses fonctions de décision et d’allocation. L’exécution live utilise trader_fix.py comme point d’entrée.

## Démarrer

Adapter exchange_config.json aux symboles et ticks de son instrument master. maker_config.json reprend ces instruments avec un prix initial, les huit sessions du market maker et sa graine. Les deux configurations fournies utilisent les instruments de l’exemple X1. Garder la configuration de l’exchange constante lorsqu’on réutilise un journal.

Dans quatre terminaux, depuis le dossier du projet :

```sh
python3 exchange_live.py ./exchange_data exchange_config.json
python3 market_maker.py ./exchange_data ./maker_data maker_config.json
TRADER_DATA_DIR=./data_TR1 python3 trader_fix.py ./exchange_data TR1 --repeg 5 --timeout 10
TRADER_DATA_DIR=./data_TR2 python3 trader_fix.py ./exchange_data TR2 --repeg 5 --timeout 10
```

Démarrer l’exchange en premier. Configurer chaque signal existant pour le dossier de son trader. Il publie ses instantanés CSV dans new_order/ et consomme les ordres terminés dans filled/. Les nouvelles lignes JSON sous l’en-tête contiennent le rapport FIX dans fix. Les lignes de fill contiennent aussi quantity, price et allocation. Pour une comptabilité par exécution, signal_fix_fills.booked_fills lit ces lignes après le déplacement habituel dans done/. La clé d’un mouvement par investisseur est (session, execution_id, investor). Si le signal calcule uniquement les positions à partir de l’allocation de l’en-tête, il peut conserver cette lecture. Utiliser un dossier séparé pour le test FIX afin de conserver les anciens historiques de simulation.

Les dossiers et numéros de séquence persistent. Un Ctrl-C du trader ou du market maker arrête les nouveaux envois et laisse les clients attendre les dernières réponses. Garder l’exchange actif pendant cette étape. Les réponses et exécutions arrivées pendant l’arrêt d’un client seront lues à son redémarrage.

## Replay et contrôle

```sh
gate/exchange-replay exchange_streams/x1_worked_calls.jsonl > results_x1.jsonl
gate/exchange-replay exchange_data/store.jsonl > results_live.jsonl
python3 market_summary.py exchange_data/store.jsonl
```

Le replay imprime une ligne par sortie, les événements avant les mises à jour de marché. Comparer les objets JSON des résultats attendus, y compris les chaînes FIX à l’octet près. market_summary mesure depuis le premier message jusqu’au dernier, ou jusqu’à l’heure de fin fournie avec --end. Ses deux colonnes de temps vide sont des pourcentages du temps écoulé, démarrage inclus. La graine et les paramètres sont dans maker_config.json.

Pour le test de panne déterministe, démarrer l’exchange avec --crash-after-store. Il quitte après avoir journalisé puis retiré le prochain fichier entrant, juste avant le traitement. Le relancer avec le même dossier et la même configuration, sans l’option.

## Intégration dans le dépôt existant

Le projet autonome fournit paths.py et utils.py pour les dépendances du trader historique. Dans le dépôt du trader, conserver ses utilitaires et sa configuration des chemins, et raccorder chaque instance à son dossier de données. Le moteur, le calcul du signal, la taille des tranches et la lecture du CSV restent ceux du projet existant. L’adaptateur répartit chaque fill proportionnellement aux lots qui restent à servir, avec la fonction split_allocation historique. Cette convention est explicite pour les annulations après exécution partielle.

