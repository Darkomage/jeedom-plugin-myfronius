# Changelog — MyFronius

> **IMPORTANT**
>
> S'il n'y a pas d'information sur la mise à jour, c'est que celle-ci concerne uniquement de la mise à jour de documentation, de traduction ou de texte.

> Historique des versions du plugin MyFronius.

## 1.3.3 — 2026-12-10

- Correction affichage infos sur les widgets.

## 1.3.2 — 2026-12-08

- Correction de l'icône.

## 1.3.1-beta — 2026-12-07

## 1.3.0-beta — 2026-12-07

Version issue des retours d'utilisateurs : décharger la batterie vers le réseau, faire profiter une charge de la batterie, et choisir qui passe en premier entre la borne et les charges.

### Pilotage de la batterie
- **Forcer la décharge** : la batterie se décharge à la puissance demandée vers le réseau (curseur en W), symétrique de « Forcer la charge depuis le réseau ». Plafonnée par la puissance AC de l'onduleur et la limitation d'injection éventuelle ; une règle horaire de gestion de la batterie réglée dans l'onduleur peut entrer en conflit. À valider sur votre installation.
- **Limiter la décharge** : plafonne la puissance de décharge ; la batterie continue d'alimenter la maison sous ce plafond.
- **Seuil de décharge forcée** : la décharge forcée s'arrête sous un niveau de charge réglable (30 % par défaut), sur la page de la batterie ou par commande. Au choix, **Attendre la remontée** (suspendue, reprise à seuil + 2 %, information « décharge suspendue (seuil) ») ou **Revenir en automatique**. Un niveau de charge inconnu suspend toujours la décharge.

### Charges pilotées
- **Seuil de décharge batterie** : au-dessus de ce niveau de charge (0 = désactivé), une charge peut démarrer sans surplus et n'est pas éteinte par la décharge de la batterie ; l'import réseau l'éteint toujours, et la reprise se fait à seuil + 2 %. Nouvelle raison « en marche (batterie) ». Une charge sur batterie ne fait pas délester une charge plus prioritaire.
- **Priorité des bornes** : chaque borne Wattpilot a une priorité (0 par défaut = avant toutes les charges, comme avant). Une charge plus prioritaire que la borne peut démarrer en comptant la puissance cédable de la borne en charge sur surplus ; la pause au branchement ne concerne plus que les charges qui ne passent pas avant la borne.

### Réglages par commande, pour les scénarios
- **Charges** : régler la priorité, l'usage de la batterie et le seuil de décharge batterie.
- **Bornes** : régler la priorité, la limite batterie surplus, le seuil de démarrage surplus et la charge sur surplus.
- **Batterie** : forcer et limiter la décharge, régler le seuil de décharge forcée et l'action au seuil.
- Sur les équipements existants, les nouvelles commandes apparaissent après la prochaine synchronisation.

## 1.2.0-beta — 2026-11-27

### Installations à plusieurs onduleurs
- **Onduleurs supplémentaires** : nouveau champ « Onduleurs supplémentaires (IP) » dans la configuration (un Primo à côté d'un GEN24, par exemple). Chaque onduleur supplémentaire a son équipement « Onduleur » avec une commande « Communication ». Le **Site PV** et la **Batterie** deviennent l'agrégat de tous les onduleurs (production, batterie, maison, taux, surplus, énergies du jour, charges pilotées, bornes, widget) ; le réseau reste celui de l'onduleur principal.
- **Plusieurs batteries** : dès deux groupes de batteries, un équipement « Groupe batterie » en lecture seule par groupe ; l'équipement « Batterie » reste l'agrégat. Le pilotage Modbus ne concerne que la batterie de l'onduleur principal.
- **Tolérance aux onduleurs qui dorment** : un onduleur supplémentaire injoignable (Datamanager éteint la nuit) vaut 0 W, avec « Communication » à 0, un seul message dans le log et une relecture par minute ; il ne ralentit pas les autres. Ses équipements restent alimentés s'il se réveille avant ses onduleurs, et son énergie du jour repart de 0 après minuit même s'il dort encore.
- **Tester la connexion** teste chaque adresse saisie (même avant de sauvegarder) et affiche une ligne par onduleur supplémentaire.
- À savoir : un changement d'adresse IP crée de nouveaux équipements (IP fixe conseillée), et retirer une adresse de la configuration ne supprime pas ses équipements.
- Les installations sans onduleur supplémentaire et avec une seule batterie ne changent pas.

### Support
- **Bouton « Générer un fichier de diagnostic »** dans la configuration du plugin : un fichier `.json` à joindre à toute demande d'aide, avec l'environnement, la découverte, les réponses brutes de la Solar API de chaque onduleur (principal et supplémentaires) et l'inventaire des équipements. Aucune donnée sensible : adresses remplacées par des alias (y compris sous la forme `192_168_1_51` des identifiants d'équipements), numéros de série remplacés par un code, mots de passe absents.

## 1.0.0-beta — 2026-11-03

Première version publique.

### Supervision
- **Équipements créés par la synchronisation** : Site PV, Batterie, Onduleur et Smart Meter (plusieurs onduleurs et compteurs pris en charge), lus par la Solar API, avec un mode standard ou expert par équipement.
- **Flux instantanés** : production PV, consommation maison, réseau et batterie, surplus disponible avec ou sans la batterie, autonomie et autoconsommation ; prise en charge du mode secours (réseau coupé).
- **Tendances** : moyennes glissantes sur 1, 5 et 15 minutes et pente sur 5 minutes de chaque flux et des surplus, pour des scénarios sans yo-yo.
- **Énergies du jour** : production PV, import, export, consommation, charge et décharge de la batterie, taux d'autoconsommation et d'autonomie du jour ; remise à zéro à minuit (heure de Jeedom), conservées au redémarrage du démon et de la box.
- **Batterie** : état de charge, mode Fronius, sens (charge, décharge, repos), temps estimés avant pleine et avant vide, tension, courant et température.
- **Onduleur** : mesures AC, puissance DC par MPPT, énergies, état et code erreur.
- **Smart Meter** : puissances, tensions et courants par phase, compteurs d'import et d'export.
- **Historisation par défaut** adaptée à chaque commande, posée à la création seulement, avec un bouton « Restaurer les défauts d'historisation ».
- **Démon Python** : cadence de lecture réglable (60 s au plus), reprise automatique après une perte de l'onduleur, bouton « Tester la connexion ».

### Pilotage (optionnel)
- **Charges pilotées sur le surplus** : n'importe quel appareil de Jeedom (puissance, état, allumer, éteindre), allumé et éteint selon sa priorité, une marge de surplus, des délais et des durées minimales ; autorisation par commande ou par formule, forçage marche / arrêt, raison de l'état, énergie absorbée du jour, actions supplémentaires à l'allumage et à l'extinction, effacement au branchement d'une voiture sur une Wattpilot.
- **Batterie par Modbus TCP** : gestion automatique, bloquer la charge ou la décharge, forcer la charge depuis le réseau, limiter la charge, réserve minimale, bouton « Tester Modbus ». Sécurités : retour automatique de l'onduleur après 120 s sans consigne, consignes refusées en mode secours, adresse des registres revérifiée avant chaque écriture.
- **Bornes Fronius Wattpilot** (seules bornes prises en charge à ce jour) : ajout par adresse et mot de passe, état en direct, mode et forçage, courant maximal, énergie, distance et heure du prochain trajet ; mot de passe chiffré dans Jeedom.

### Affichage
- **Widget « Site PV »** (dashboard et mobile) : flux animés, batterie, charges pilotées, indicateurs et pastilles d'état, boutons de pilotage de la batterie, thèmes clair et sombre.
- **Widget « Borne »** (dashboard et mobile) : état, mode, forçage et réglages de la borne.

## 1.3.3 — 2026-12-10

- Correction affichage infos sur les widgets.

## 1.3.2 — 2026-12-08

- Correction de l'icône.

## 1.2.0 — 2026-11-27

### Installations à plusieurs onduleurs
- **Onduleurs supplémentaires** : nouveau champ « Onduleurs supplémentaires (IP) » dans la configuration (un Primo à côté d'un GEN24, par exemple). Chaque onduleur supplémentaire a son équipement « Onduleur » avec une commande « Communication ». Le **Site PV** et la **Batterie** deviennent l'agrégat de tous les onduleurs (production, batterie, maison, taux, surplus, énergies du jour, charges pilotées, bornes, widget) ; le réseau reste celui de l'onduleur principal.
- **Plusieurs batteries** : dès deux groupes de batteries, un équipement « Groupe batterie » en lecture seule par groupe ; l'équipement « Batterie » reste l'agrégat. Le pilotage Modbus ne concerne que la batterie de l'onduleur principal.
- **Tolérance aux onduleurs qui dorment** : un onduleur supplémentaire injoignable (Datamanager éteint la nuit) vaut 0 W, avec « Communication » à 0, un seul message dans le log et une relecture par minute ; il ne ralentit pas les autres. Ses équipements restent alimentés s'il se réveille avant ses onduleurs, et son énergie du jour repart de 0 après minuit même s'il dort encore.
- **Tester la connexion** teste chaque adresse saisie (même avant de sauvegarder) et affiche une ligne par onduleur supplémentaire.
- À savoir : un changement d'adresse IP crée de nouveaux équipements (IP fixe conseillée), et retirer une adresse de la configuration ne supprime pas ses équipements.
- Les installations sans onduleur supplémentaire et avec une seule batterie ne changent pas.

### Support
- **Bouton « Générer un fichier de diagnostic »** dans la configuration du plugin : un fichier `.json` à joindre à toute demande d'aide, avec l'environnement, la découverte, les réponses brutes de la Solar API de chaque onduleur (principal et supplémentaires) et l'inventaire des équipements. Aucune donnée sensible : adresses remplacées par des alias (y compris sous la forme `192_168_1_51` des identifiants d'équipements), numéros de série remplacés par un code, mots de passe absents.

## 1.0.0 — 2026-11-05

Première version stable.

### Supervision
- **Équipements créés par la synchronisation** : Site PV, Batterie, Onduleur et Smart Meter (plusieurs onduleurs et compteurs pris en charge), lus par la Solar API, avec un mode standard ou expert par équipement.
- **Flux instantanés** : production PV, consommation maison, réseau et batterie, surplus disponible avec ou sans la batterie, autonomie et autoconsommation ; prise en charge du mode secours (réseau coupé).
- **Tendances** : moyennes glissantes sur 1, 5 et 15 minutes et pente sur 5 minutes de chaque flux et des surplus, pour des scénarios sans yo-yo.
- **Énergies du jour** : production PV, import, export, consommation, charge et décharge de la batterie, taux d'autoconsommation et d'autonomie du jour ; remise à zéro à minuit (heure de Jeedom), conservées au redémarrage du démon et de la box.
- **Batterie** : état de charge, mode Fronius, sens (charge, décharge, repos), temps estimés avant pleine et avant vide, tension, courant et température.
- **Onduleur** : mesures AC, puissance DC par MPPT, énergies, état et code erreur.
- **Smart Meter** : puissances, tensions et courants par phase, compteurs d'import et d'export.
- **Historisation par défaut** adaptée à chaque commande, posée à la création seulement, avec un bouton « Restaurer les défauts d'historisation ».
- **Démon Python** : cadence de lecture réglable (60 s au plus), reprise automatique après une perte de l'onduleur, bouton « Tester la connexion ».

### Pilotage (optionnel)
- **Charges pilotées sur le surplus** : n'importe quel appareil de Jeedom (puissance, état, allumer, éteindre), allumé et éteint selon sa priorité, une marge de surplus, des délais et des durées minimales ; autorisation par commande ou par formule, forçage marche / arrêt, raison de l'état, énergie absorbée du jour, actions supplémentaires à l'allumage et à l'extinction, effacement au branchement d'une voiture sur une Wattpilot.
- **Batterie par Modbus TCP** : gestion automatique, bloquer la charge ou la décharge, forcer la charge depuis le réseau, limiter la charge, réserve minimale, bouton « Tester Modbus ». Sécurités : retour automatique de l'onduleur après 120 s sans consigne, consignes refusées en mode secours, adresse des registres revérifiée avant chaque écriture.
- **Bornes Fronius Wattpilot** (seules bornes prises en charge à ce jour) : ajout par adresse et mot de passe, état en direct, mode et forçage, courant maximal, énergie, distance et heure du prochain trajet ; mot de passe chiffré dans Jeedom.

### Affichage
- **Widget « Site PV »** (dashboard et mobile) : flux animés, batterie, charges pilotées, indicateurs et pastilles d'état, boutons de pilotage de la batterie, thèmes clair et sombre.
- **Widget « Borne »** (dashboard et mobile) : état, mode, forçage et réglages de la borne.
