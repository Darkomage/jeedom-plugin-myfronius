# This file is part of Jeedom.
#
# Jeedom is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Jeedom is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Jeedom. If not, see <http://www.gnu.org/licenses/>.

"""
Cœur du démon, indépendant de la lib Jeedom et de l'horloge : découverte au démarrage (retentée
tant qu'elle échoue), cycle de lecture, calcul, filtrage, envoi, persistance, backoff.

``demond.py`` ne fait qu'instancier :class:`Daemon` avec le vrai client, le vrai envoi
(l'envoi ordonné ``OrderedSender``, cf. sender.py) et boucler sur :meth:`Daemon.run_cycle`.
"""

import datetime
import logging
import os
import threading
import time

from .calculator import SiteCalculator, normalize
from .deadband import Deadband
from .discovery import discover, discovery_by_host
from .state import load_state, save_state

BACKOFF_AFTER_FAILURES = 3   # nombre d'échecs consécutifs avant d'allonger le cycle
BACKOFF_MAX = 60.0           # secondes (≥ MAX_CYCLE : jamais plus court que la cadence)
# Fin du secours sans Smart Meter connu (découverte faite pendant la coupure) : redécouverte
# toutes les METER_RETRY s pendant METER_WATCH s, le compteur pouvant revenir après l'onduleur
METER_RETRY = 60.0
METER_WATCH = 600.0
# Hôtes Solar API supplémentaires (spec onduleurs supplémentaires §4.4) : un hôte dont le PowerFlow
# ne répond pas n'est relu que toutes les EXTRA_RETRY s ; injoignable ou incomplet à la découverte
# (onduleurs en veille, stockage en échec), sa découverte est retentée toutes les EXTRA_REDISCOVER s
# (entrées reprises de la dernière découverte réussie). Même délai pour le stockage du principal.
EXTRA_RETRY = 60.0
EXTRA_REDISCOVER = 300.0

# Bornes de la cadence (s), identiques à myfronius::MIN_CYCLE / MAX_CYCLE côté PHP. Le maximum
# garde deux cycles sous MAX_GAP (intégration des énergies) et sous REVERT_SECONDS (retour
# automatique de la consigne batterie).
MIN_CYCLE = 5.0
MAX_CYCLE = 60.0

# Marqueur déposé par Jeedom (à côté de state.json) quand un ordre de mode batterie n'a pas pu être
# transmis au démon : la consigne persistée est alors périmée, le démon revient en automatique
BATTERY_RESET_FILE = 'battery_reset'

# Copie persistante de l'état journalier (hors tmpfs, survit au redémarrage de la box) : écrite au
# plus toutes les PERSIST_INTERVAL secondes (usure de la mémoire flash), au changement de jour, à
# chaque consigne batterie et à l'arrêt. Au pire, un redémarrage de la box perd ce délai d'intégration.
# La consigne batterie n'en est jamais reprise, mais son mode y est lu au redémarrage de la box pour
# remettre à zéro le StorCtl_Mod laissé par le plugin : d'où l'écriture forcée à chaque consigne.
PERSIST_INTERVAL = 300.0

# Liaison de borne sans progression, ou session non établie, au-delà de ce délai (s) : jugée bloquée
# (Daemon._watch_links).
# Supérieur au silence toléré (120 s) plus un timeout de lecture, pour ne jamais doubler la
# reconnexion normale ; l'attente entre deux tentatives n'est pas comptée.
LINK_STUCK_AFTER = 180.0
# Attente globale (s), à l'arrêt, que les liaisons ferment leur connexion (trame close) avant la fin
# du processus : deamon_stop envoie SIGKILL 3 s après SIGTERM, et le flush des derniers lots dure
# jusqu'à 2 s.
LINK_CLOSE_TIMEOUT = 1.0


def _valid_extra_part(part):
    """Découverte mémorisée d'un hôte supplémentaire exploitable : ``host`` dict, ``inverters``
    (avec ``eq_id`` et ``device_id``) et ``groups`` listes de dicts."""
    if not isinstance(part, dict) or not isinstance(part.get('host') or {}, dict):
        return False
    inverters, groups = part.get('inverters') or [], part.get('groups') or []
    if not isinstance(inverters, list) or not isinstance(groups, list):
        return False
    if not all(isinstance(g, dict) for g in groups):
        return False
    return all(isinstance(i, dict) and i.get('eq_id') and i.get('device_id') is not None for i in inverters)


def main_host_soc(output, groups):
    """SOC (%) de la batterie de l'hôte principal, celle que pilote Modbus (seuil de la décharge
    forcée, spec D2) : avec ≥ 2 groupes, celui du groupe principal ``groups[0]`` (``battery`` porte
    alors le SOC agrégé), sinon celui de ``battery``. None si inconnu ce cycle."""
    if len(groups or []) >= 2:
        data = output.get((groups[0] or {}).get('eq_id')) or {}
    else:
        data = output.get('battery') or {}
    soc = data.get('soc') if isinstance(data, dict) else None
    if isinstance(soc, bool) or not isinstance(soc, (int, float)):
        return None
    return float(soc)


def bound_cycle(value):
    """Cadence ramenée dans [MIN_CYCLE, MAX_CYCLE]."""
    return min(max(float(value), MIN_CYCLE), MAX_CYCLE)


class Daemon:
    """Une instance = un site. ``send(payload)`` est appelé par le cycle, et aussi hors cycle
    (liaisons des bornes, ``battery_command``, arrêt), toujours sous ``_send_lock``."""

    def __init__(self, client, send, cycle, statefile, capacity_wh=None, today_fn=None,
                 chargers=None, link_factory=None, modbus_client=None, persistfile=None,
                 extra_clients=None, discharge_floor=None, discharge_floor_mode=None):
        self.client = client
        # Hôtes supplémentaires [(clé d'hôte, hôte, SolarApiClient)] : lus après l'hôte principal,
        # leur échec ne fait jamais échouer le cycle
        self.extra_clients = list(extra_clients or [])
        self._extra_status = {}          # clé -> {'ok': None|bool, 'retry_at': s} (relecture 1/min)
        self._extra_discovery = None     # dernière découverte réussie par hôte (persistée), chargée à la 1re découverte
        self._extra_unreachable = []     # hôtes injoignables ou incomplets à la dernière découverte
        self._extra_rediscover_at = None
        self._main_key = None            # clé de l'hôte principal (découverte courante)
        self._modbus_blocked_warned = False   # pilotage refusé : hôte principal sans batterie
        self._extra_storage_warned = set()
        self._inverters_unread = set()   # eq_id des onduleurs en échec de lecture (log de transition)
        self.send = send
        self.cycle = float(cycle)
        self.statefile = statefile
        self.persistfile = persistfile or None
        self._persist_at = None      # horodatage et jour de la dernière copie persistante
        self._persist_day = None
        self.capacity_wh = capacity_wh
        self.today_fn = today_fn or datetime.date.today
        self.discovery = None
        self.calculator = None
        self.deadband = Deadband()
        self.failures = 0
        self.comm_ok = None          # None = jamais signalé, sinon bool
        self._resync = False
        self._storage_warned = False
        self._backup_active = False
        # SOC de la batterie de l'hôte principal au dernier cycle (seuil de la décharge forcée) :
        # repris par l'apply immédiat d'un ordre (thread du socket) ; None = inconnu (sous le seuil)
        self._main_soc = None
        self._meter_watch_until = None   # échéance de la recherche du Smart Meter après un secours
        self._meter_retry_at = 0.0
        # Pilotage batterie par Modbus (spec §12) : consigne persistée avec l'état journalier, mais
        # reprise UNIQUEMENT depuis le dossier temporaire (jamais la copie persistante). Il est vidé
        # avec le marqueur battery_reset au redémarrage de la box : la batterie revient alors en
        # automatique, plutôt que de rétablir une consigne ancienne ou un ordre « auto » perdu.
        self.battery_control = None
        if modbus_client is not None:
            from .modbus import BatteryControl
            saved = load_state(self.statefile) or {}
            self.battery_control = BatteryControl(modbus_client, state=saved.get('battery_control'))
            if saved.get('battery_control') is None and self.persistfile:
                # Box redémarrée pendant un mode ≠ auto (ou un retour en auto non écrit) : consigne
                # non reprise, mais le StorCtl_Mod laissé par le plugin est remis à zéro une fois
                # (sinon pris pour celui d'un autre maître Modbus et jamais nettoyé)
                persisted = (load_state(self.persistfile) or {}).get('battery_control')
                if isinstance(persisted, dict) and (persisted.get('mode', 'auto') != 'auto'
                                                    or persisted.get('needs_reset')):
                    self.battery_control._needs_reset = True
            # Seuil de la décharge forcée : réglage Jeedom transmis au démarrage (jamais persisté)
            if discharge_floor is not None or discharge_floor_mode is not None:
                self.battery_control.configure_floor(
                    self.battery_control.floor if discharge_floor is None else discharge_floor,
                    self.battery_control.floor_mode if discharge_floor_mode is None else discharge_floor_mode)
            self._battery_reset_file = os.path.join(os.path.dirname(os.path.abspath(statefile)), BATTERY_RESET_FILE)
            logging.info('[battery] pilotage Modbus actif (mode restauré : %s)', self.battery_control.mode)
        # Le deadband et l'envoi sont partagés avec les threads des bornes
        self._send_lock = threading.Lock()
        # Bornes Wattpilot : une liaison (thread) par borne, démarrée tout de suite
        self.links = {}
        factory = self._link_factory = link_factory or self._default_link_factory
        for charger in chargers or []:
            logical_id = str(charger.get('logical_id') or '')
            host = str(charger.get('host') or '')
            if not logical_id or not host:
                logging.warning('[charger] entrée ignorée (logical_id ou host manquant): %s', charger)
                continue
            link = factory(logical_id, host, str(charger.get('password') or ''))
            self.links[logical_id] = link
            link.start()
            logging.info('[charger] liaison démarrée pour %s (%s)', logical_id, host)

    def _default_link_factory(self, logical_id, host, password):
        from .wattpilot import WattpilotLink
        return WattpilotLink(logical_id, host, password, on_update=self.push_charger)

    def push_charger(self, logical_id, now=None):
        """Pousse immédiatement l'état d'une borne (appelé par sa liaison sur événement)."""
        link = self.links.get(logical_id)
        if link is None:
            return
        with self._send_lock:
            payload = self.deadband.filter({logical_id: link.snapshot()}, time.time() if now is None else now)
            if payload:
                self.send(payload)

    def _charger_power(self):
        """Somme des puissances de charge des bornes connectées (W)."""
        total = 0.0
        for link in self.links.values():
            snap = link.snapshot()
            if snap.get('connected') and snap.get('p') is not None:
                total += float(snap['p'])
        return total

    # ------------------------------------------------------------------

    def request_resync(self):
        """Demande (depuis le socket) une nouvelle découverte au prochain cycle."""
        self._resync = True

    def charger_command(self, logical_id, cmd, value=None):
        """Route un ordre Jeedom vers la borne. False si la borne est inconnue."""
        link = self.links.get(logical_id)
        if link is None:
            logging.warning('[charger] ordre pour une borne inconnue: %s', logical_id)
            return False
        link.send_command(cmd, value)
        return True

    def battery_command(self, cmd, value=None):
        """Consigne batterie depuis Jeedom ; appliquée au prochain cycle (ou tout de suite).
        ``discharge_floor`` : value = {'floor': %, 'mode': 'wait'|'auto'} (seuil de la décharge forcée)."""
        if self.battery_control is None:
            logging.warning('[battery] ordre %s ignoré : pilotage Modbus désactivé', cmd)
            return False
        if cmd == 'discharge_floor' and not self._modbus_allowed():
            # Pilotage suspendu (hôte principal sans batterie) : le réglage est enregistré pour la
            # reprise, sans apply ni envoi
            floor = value if isinstance(value, dict) else {}
            return self.battery_control.configure_floor(floor.get('floor'), floor.get('mode'))
        if not self._modbus_allowed():
            logging.warning("[battery] ordre %s ignoré : l'hôte principal n'a aucune batterie", cmd)
            return False
        if cmd == 'discharge_floor':
            floor = value if isinstance(value, dict) else {}
            ok = self.battery_control.configure_floor(floor.get('floor'), floor.get('mode'))
        else:
            ok = self.battery_control.request(cmd, value, backup_active=self._backup_active)
        if ok:
            logging.info('[battery] consigne %s%s', cmd, '' if value is None else ' = %s' % value)
            # Application immédiate pour ne pas attendre le cycle (seuil jugé sur le dernier SOC
            # connu de l'hôte principal), puis remontée à Jeedom
            out = self.battery_control.apply(backup_active=self._backup_active, soc=self._main_soc)
            with self._send_lock:
                payload = self.deadband.filter({'battery': out}, time.time())
                if payload:
                    self.send(payload)
            self._save_state(force_persist=True)
        return ok

    def _modbus_allowed(self):
        """Écriture Modbus permise : la découverte courante ne dit pas que l'hôte principal est sans
        batterie (``battery.main_battery`` false ; clé absente = ancienne découverte, permise). Le
        pilotage Modbus vise l'onduleur principal : jamais d'écriture pour une batterie d'hôte
        supplémentaire. Refus journalisé une fois (jusqu'au retour d'une batterie principale)."""
        battery = (self.discovery or {}).get('battery') or {}
        if battery.get('main_battery', True) is not False:
            self._modbus_blocked_warned = False
            return True
        if not self._modbus_blocked_warned:
            logging.warning("[battery] pilotage Modbus suspendu : l'hôte principal n'a aucune batterie "
                            "(aucune écriture tant que la découverte n'en trouve pas)")
            self._modbus_blocked_warned = True
        return False

    def _check_battery_reset(self):
        """Ordre de mode perdu côté Jeedom (marqueur) : retour en automatique, marqueur consommé."""
        if self.battery_control is None or not os.path.exists(self._battery_reset_file):
            return
        try:
            os.remove(self._battery_reset_file)
        except OSError as exc:
            logging.warning('[battery] marqueur %s non supprimé: %s', self._battery_reset_file, exc)
        logging.warning('[battery] ordre de pilotage non transmis par Jeedom (démon injoignable) : '
                        'consigne %s abandonnée, retour en gestion automatique', self.battery_control.mode)
        self.battery_control.request('auto')
        self._save_state(force_persist=True)

    def _load_state(self):
        """État du dossier temporaire (réécrit à chaque cycle) ; à défaut (tmpfs vidé par un
        redémarrage de la box), la copie persistante. None si aucun des deux n'est lisible."""
        state = load_state(self.statefile)
        if state is None and self.persistfile:
            state = load_state(self.persistfile)
            if state is not None:
                logging.info('[state] état restauré depuis la copie persistante %s', self.persistfile)
        return state

    def _save_state(self, now=None, force_persist=False):
        if self.calculator is None:
            # Avant la première découverte : seule la consigne batterie change, le reste de l'état
            # sur disque (énergies du jour) est conservé
            if self.battery_control is None:
                return
            state = self._load_state() or {}
            state['battery_control'] = self.battery_control.export_state()
        else:
            state = self.calculator.export_state()
            if self.battery_control is not None:
                state['battery_control'] = self.battery_control.export_state()
        if self._extra_discovery:
            # Copie : battery_command sauvegarde depuis le thread du socket pendant qu'une
            # découverte peut modifier le dict (json.dump lèverait RuntimeError)
            state['extra_discovery'] = dict(self._extra_discovery)
        try:
            save_state(self.statefile, state)
        except OSError as exc:
            logging.warning('[state] sauvegarde impossible: %s', exc)
        self._save_persistent(state, time.time() if now is None else now, force_persist)

    def _save_persistent(self, state, now, force=False):
        """Copie persistante, écrite rarement (voir PERSIST_INTERVAL)."""
        if not self.persistfile:
            return
        if (not force and self._persist_at is not None and 0 <= now - self._persist_at < PERSIST_INTERVAL
                and state.get('day') == self._persist_day):
            return
        try:
            save_state(self.persistfile, state)
        except OSError as exc:
            logging.warning('[state] copie persistante impossible: %s', exc)
            return
        self._persist_at = now
        self._persist_day = state.get('day')

    def stop(self):
        """Arrête les liaisons des bornes et envoie leur dernier état (« Connexion borne » à 0,
        mesures à zéro) hors filtre : les threads des liaisons, bloqués dans recv, ne le feraient
        pas avant la fin du processus. La copie persistante de l'état est mise à jour. Les liaisons
        ont ensuite LINK_CLOSE_TIMEOUT s pour fermer proprement leur connexion."""
        try:
            self._save_state(force_persist=True)
        except Exception as exc:
            logging.warning("[state] sauvegarde à l'arrêt impossible: %s", exc)
        for link in self.links.values():
            link.stop()
        if self.links:
            from .wattpilot import charger_output
            with self._send_lock:
                self.send({logical_id: charger_output({}, False) for logical_id in self.links})
        deadline = time.monotonic() + LINK_CLOSE_TIMEOUT
        for link in self.links.values():
            try:
                link.join(max(0.0, deadline - time.monotonic()))
            except Exception:           # liaison jamais démarrée
                pass

    def on_send_failure(self):
        """Lot non livré à Jeedom (appelé par le thread d'envoi) : le filtre de variation oublie ce
        qu'il croyait envoyé, le lot suivant repart complet. Pas d'interblocage : les détenteurs du
        verrou ne font qu'une mise en file non bloquante."""
        with self._send_lock:
            self.deadband.reset()

    def _watch_links(self):
        """Liaison de borne bloquée (sans progression, ou session non établie, depuis LINK_STUCK_AFTER s,
        hors attente de reconnexion) : état du dialogue et pile du thread journalisés pour le
        diagnostic, puis nouvelle liaison. Un thread Python ne peut pas être tué : l'ancien, arrêté,
        se termine s'il se débloque un jour."""
        for logical_id, link in list(self.links.items()):
            stuck = getattr(link, 'stuck', None)
            if not callable(stuck) or not stuck(time.monotonic(), LINK_STUCK_AFTER):
                continue
            diagnosis = getattr(link, 'diagnosis', None)
            logging.error('[charger] liaison %s bloquée à l\'étape « %s » (sans progression ou non établie '
                          'depuis plus de %.0fs) : nouvelle liaison. État : %s. Pile du thread :\n%s',
                          logical_id, link.stage, LINK_STUCK_AFTER,
                          diagnosis() if callable(diagnosis) else '?', link.stack())
            link.stop()
            fresh = self._link_factory(logical_id, link.host, link.password)
            self.links[logical_id] = fresh
            fresh.start()

    def run_cycle(self, now):
        """Exécute un cycle complet. Renvoie le délai (s) avant le prochain cycle."""
        self._watch_links()
        self._check_battery_reset()
        self._watch_meter_return(now)
        self._watch_extra_hosts(now)
        try:
            if self.discovery is None or self._resync:
                self._do_discovery(now)
            self._do_read(now)
            self.failures = 0
            self._set_comm(True, now)
            return self.cycle
        except Exception as exc:  # toute erreur = cycle en échec, le démon continue
            self.failures += 1
            logging.error('[cycle] échec %d: %s', self.failures, exc)
            logging.debug('[cycle] détail', exc_info=True)
            self._set_comm(False, now)
            # SOC du dernier cycle réussi périmé : un ordre reçu pendant la panne (apply immédiat du
            # thread du socket) est jugé sur un SOC inconnu, donc sous le seuil (sûr)
            self._main_soc = None
            # Perte de communication signalée à chaque cycle en échec (hors filtre) : Jeedom relance
            # ainsi la décision des charges pilotées, qui ne doivent pas rester sur des flux figés.
            # Les bornes sont indépendantes de l'onduleur : on les remonte quand même.
            with self._send_lock:
                payload = {'site': {'comm_ok': 0}}
                payload.update(self.deadband.filter(self._charger_outputs(), now))
                if self.battery_control is not None and self._modbus_allowed():
                    # Consigne plus entretenue (apply() suit la lecture Solar API) : l'onduleur
                    # revient seul en automatique après RvrtTms. Mémorisé comme envoyé pour que
                    # la vraie valeur reparte au retour, même après un ordre pendant la panne.
                    battery = {'ctrl_active': 0}
                    payload['battery'] = battery
                    self.deadband.mark({'battery': battery})
                self.send(payload)
            return self._backoff_delay()

    def _charger_outputs(self):
        return {logical_id: link.snapshot() for logical_id, link in self.links.items()}

    # ------------------------------------------------------------------

    def _do_discovery(self, now=None):
        now = time.time() if now is None else now
        # Découverte en mémoire : groupes de stockage du principal repris si son stockage ne répond pas
        if self.extra_clients:
            discovery = discover(self.client, extras=self.extra_clients, previous=self._extra_previous(),
                                 previous_discovery=self.discovery)
        else:
            discovery = discover(self.client, previous_discovery=self.discovery)
        # Identité exacte de l'onduleur par Modbus (modèle SunSpec 1) quand le pilotage est activé :
        # premier onduleur de l'hôte principal seulement, jamais celui d'un hôte supplémentaire
        main_inverter = next((i for i in discovery.get('inverters') or []
                              if i.get('host_role', 'main') == 'main'), None)
        if self.battery_control is not None and main_inverter is not None:
            try:
                from .modbus import read_common_info
                common = read_common_info(self.battery_control.client)
                if common:
                    inv = main_inverter
                    for key in ('manufacturer', 'model', 'serial'):
                        if common.get(key):
                            inv[key] = common[key]
                    if common.get('version'):
                        inv['firmware'] = common['version']
                    # Marqueur : la découverte PHP (démon arrêté) conserve cette identité
                    inv['identity_source'] = 'modbus'
                    logging.info('[discovery] identité Modbus : %s %s (%s)', common.get('manufacturer'), common.get('model'), common.get('serial'))
            except Exception as exc:
                logging.warning('[discovery] identité Modbus indisponible : %s', exc)
        self.discovery = discovery
        self._resync = False
        self._remember_extra_discovery(discovery)
        self._schedule_rediscovery(discovery, now)
        battery = discovery.get('battery') or {}
        groups = battery.get('groups')
        if len(groups or []) >= 2:
            # Plusieurs groupes : capacités par groupe (calculateur) ; la capacité saisie n'est que
            # le repli du groupe principal (spec onduleurs supplémentaires §4.5), jamais la somme
            capacity = self.capacity_wh
        else:
            capacity = battery.get('capacity_max') or battery.get('capacity_designed') or self.capacity_wh
        if self.calculator is not None:
            # Resync (« Rafraîchir », Synchroniser) : calculateur conservé, fenêtres de tendance et
            # window_complete compris ; seuls capacité, meter primaire et groupes sont mis à jour
            self.calculator.reconfigure(capacity_wh=capacity, primary_meter=discovery.get('primary_meter'),
                                        groups=groups)
        else:
            previous_state = self._load_state()
            if isinstance(previous_state, dict):
                previous_state = {k: v for k, v in previous_state.items()
                                  if k not in ('battery_control', 'extra_discovery')}
            self.calculator = SiteCalculator(capacity_wh=capacity,
                                             primary_meter=discovery.get('primary_meter'),
                                             state=previous_state, groups=groups)
        self.deadband.reset()
        self._storage_warned = False
        self._extra_storage_warned.clear()
        self.send({'_discovery': discovery})
        logging.info('[discovery] envoyée à Jeedom')

    # --- hôtes supplémentaires : découverte persistée, redécouverte -----------------------------

    def _extra_previous(self):
        """Dernières découvertes réussies par hôte supplémentaire configuré, chargées une fois depuis
        l'état (dossier temporaire, sinon copie persistante) : un hôte endormi au redémarrage du
        démon garde ses équipements."""
        if self._extra_discovery is None:
            saved = (self._load_state() or {}).get('extra_discovery')
            keys = {key for key, _, _ in self.extra_clients}
            self._extra_discovery = {}
            for key, part in (saved.items() if isinstance(saved, dict) else ()):
                if key not in keys:
                    continue
                if _valid_extra_part(part):
                    self._extra_discovery[key] = part
                else:
                    logging.warning("[state] découverte mémorisée de l'hôte %s malformée : ignorée", key)
        return self._extra_discovery

    def _remember_extra_discovery(self, discovery):
        """Mémorise la part de chaque hôte supplémentaire joignable et complet (un hôte incomplet est
        marqué injoignable par la découverte : sa part mémorisée n'est pas écrasée)."""
        if not self.extra_clients:
            return
        stored = self._extra_previous()
        for key, part in discovery_by_host(discovery).items():
            if key in stored and not any(inv.get('channels') for inv in part.get('inverters') or []):
                # Datamanager réveillé mais onduleurs en veille (canaux vides) : la découverte
                # complète précédente reste la référence
                continue
            stored[key] = part

    def _schedule_rediscovery(self, discovery, now):
        """Redécouverte dans EXTRA_REDISCOVER s des hôtes injoignables ou incomplets (onduleurs en
        veille, stockage en échec : entrées précédentes reprises) jusqu'à une découverte complète."""
        hosts = discovery.get('hosts') or []
        self._main_key = next((h.get('host_key') for h in hosts if h.get('role') == 'main'), None)
        self._extra_unreachable = [h.get('host_key') for h in hosts
                                   if (h.get('role') == 'extra' and not h.get('reachable')) or h.get('incomplete')]
        if self._extra_unreachable:
            self._extra_rediscover_at = now + EXTRA_REDISCOVER
            logging.info('[discovery] hôte(s) injoignable(s) ou incomplet(s) %s : nouvelle tentative dans %.0f min',
                         ', '.join(self._extra_unreachable), EXTRA_REDISCOVER / 60)
        else:
            self._extra_rediscover_at = None

    def _watch_extra_hosts(self, now):
        """Hôte injoignable à la découverte : nouvelle découverte (renvoyée à Jeedom) toutes les
        EXTRA_REDISCOVER s s'il répond. Relu avec succès depuis son échec : découverte directe. Sinon
        une sonde de son PowerFlow, qui tient lieu de relecture du cycle : jamais sonde, relecture et
        découverte du même hôte endormi dans un cycle."""
        if self._extra_rediscover_at is None or self._resync or now < self._extra_rediscover_at:
            return
        self._extra_rediscover_at = now + EXTRA_REDISCOVER
        clients = {key: client for key, _, client in self.extra_clients}
        for key in self._extra_unreachable:
            client = clients.get(key)
            if client is None:
                if key == self._main_key:
                    # Stockage du principal en échec à la découverte : l'hôte est relu à chaque cycle
                    logging.info('[discovery] hôte principal %s : nouvelle découverte', key)
                    self._resync = True
                    return
                continue
            status = self._extra_status.setdefault(key, {'ok': None, 'retry_at': 0.0})
            if status['ok'] is not True:
                try:
                    client.power_flow()
                except Exception as exc:
                    logging.debug('[discovery] hôte %s toujours injoignable: %s', key, exc)
                    status.update(ok=False, retry_at=now + EXTRA_RETRY)   # relecture du cycle faite
                    continue
                status['retry_at'] = 0.0      # joignable : relu dans ce cycle, retour journalisé
            logging.info('[discovery] hôte %s joignable : nouvelle découverte', key)
            self._resync = True
            return

    # --- lecture ----------------------------------------------------------------------------

    def _read_inverter(self, client, inv):
        """(lu, CommonInverterData) d'un onduleur ; échec journalisé à la transition seulement."""
        eq_id = inv.get('eq_id') or 'inverter_' + str(inv['device_id'])
        try:
            data = client.inverter(inv['device_id'])
        except Exception as exc:
            if eq_id not in self._inverters_unread:
                self._inverters_unread.add(eq_id)
                logging.warning('[cycle] onduleur %s non lu: %s', eq_id, exc)
            return False, None
        if eq_id in self._inverters_unread:
            self._inverters_unread.discard(eq_id)
            logging.info('[cycle] onduleur %s de nouveau lu', eq_id)
        return True, data

    def _main_has_storage(self, d):
        """Stockage de l'hôte principal à lire : un de ses groupes vient d'un contrôleur.
        ``storage_ok`` ne suffit plus (il peut venir d'un groupe d'hôte supplémentaire)."""
        battery = d.get('battery') or {}
        groups = battery.get('groups')
        if groups is None:                      # découverte d'avant les groupes de batteries
            return bool(battery.get('storage_ok'))
        extra_keys = {key for key, _, _ in self.extra_clients}
        return any(g.get('source') == 'storage' and g.get('host_key') not in extra_keys for g in groups)

    def _read_extras(self, now, d, groups):
        """Entrées ``extras`` de normalize, une par hôte supplémentaire configuré."""
        by_host = {}
        for inv in d.get('inverters') or []:
            if inv.get('host_role') == 'extra':
                by_host.setdefault(inv.get('host_key'), []).append(inv)
        storage_hosts = {g.get('host_key') for g in groups if g.get('source') == 'storage'}
        return [self._read_extra(key, client, by_host.get(key, []), key in storage_hosts, now)
                for key, _, client in self.extra_clients]

    def _read_extra(self, key, client, inverters, read_storage, now):
        """Lecture d'un hôte supplémentaire, sans jamais lever. En échec (PowerFlow sans réponse) ou
        en attente de relecture : ``ok`` False et tous ses onduleurs à None (pac 0, comm_ok 0)."""
        status = self._extra_status.setdefault(key, {'ok': None, 'retry_at': 0.0})
        extra = {'host_key': key, 'ok': False, 'power_flow': None,
                 'inverters': {inv.get('eq_id'): None for inv in inverters}, 'storages': None}
        if status['ok'] is False and now < status['retry_at']:
            return extra
        try:
            power_flow = client.power_flow() or {}
        except Exception as exc:
            if status['ok'] is not False:
                logging.warning('[cycle] hôte %s injoignable (%s) : 0 W et communication à 0 sur ses '
                                'équipements, relecture toutes les %.0f s', key, exc, EXTRA_RETRY)
            status.update(ok=False, retry_at=now + EXTRA_RETRY)
            return extra
        if status['ok'] is False:
            logging.info('[cycle] hôte %s de nouveau joignable', key)
        status['ok'] = True
        extra.update(ok=True, power_flow=power_flow)
        for inv in inverters:
            _, data = self._read_inverter(client, inv)
            extra['inverters'][inv.get('eq_id')] = data   # None : onduleur en veille (pac 0, comm_ok 1)
        if read_storage:
            try:
                extra['storages'] = client.storages()
                self._extra_storage_warned.discard(key)
            except Exception as exc:
                if key not in self._extra_storage_warned:
                    logging.warning("[cycle] stockage de l'hôte %s non lu (détails figés): %s", key, exc)
                    self._extra_storage_warned.add(key)
        return extra

    def _do_read(self, now):
        d = self.discovery
        power_flow = self.client.power_flow()

        # Onduleurs de l'hôte principal (ceux des hôtes supplémentaires : _read_extras)
        inverters = {}
        for inv in d.get('inverters') or []:
            if inv.get('host_role', 'main') != 'main':
                continue
            ok, data = self._read_inverter(self.client, inv)
            if ok:
                inverters[inv.get('eq_id') or inv['device_id']] = data

        meters = {}
        if d.get('meters'):
            try:
                meters = self.client.meters()
            except Exception as exc:
                logging.warning('[cycle] compteurs non lus: %s', exc)

        storages = None
        if self._main_has_storage(d):
            try:
                storages = self.client.storages()
                self._storage_warned = False
            except Exception as exc:
                if not self._storage_warned:
                    logging.warning('[cycle] stockage non lu (les détails batterie sont figés): %s', exc)
                    self._storage_warned = True

        # Mêmes groupes que ceux du calculateur (découverte courante)
        groups = (d.get('battery') or {}).get('groups') or []
        extras = self._read_extras(now, d, groups) if self.extra_clients else None
        sample = normalize(power_flow, inverters, meters, storages, extras=extras, groups=groups)
        output = self.calculator.update(sample, now, self.today_fn(), ev_power=self._charger_power())
        output.setdefault('site', {})['comm_ok'] = 1
        was_backup, self._backup_active = self._backup_active, bool(output['site'].get('backup_mode', 0))
        if was_backup and not self._backup_active and not d.get('meters'):
            logging.info('[backup] fin du secours : recherche du Smart Meter')
            self._meter_watch_until = now + METER_WATCH
            self._meter_retry_at = now
        elif self._backup_active and self._meter_watch_until is not None:
            # Fausse fin (onduleur qui redémarre : 12-14 s hors secours) : recherche abandonnée,
            # relancée à la vraie fin du secours
            logging.info('[backup] retour en secours : recherche du Smart Meter suspendue')
            self._meter_watch_until = None
        if self.battery_control is not None and self._modbus_allowed():
            self._main_soc = main_host_soc(output, groups)
            output.setdefault('battery', {}).update(
                self.battery_control.apply(backup_active=self._backup_active, soc=self._main_soc))
        with self._send_lock:
            # Instantané des bornes pris sous le verrou, après les E/S Modbus : une poussée plus
            # récente de la liaison (reconnexion) n'est pas écrasée par un état périmé
            output.update(self._charger_outputs())
            payload = self.deadband.filter(output, now)
            if payload:
                self.send(payload)
        self._save_state(now)

    def _watch_meter_return(self, now):
        """Après un secours, redécouvre jusqu'au retour du Smart Meter (ou abandon à l'échéance)."""
        if self._meter_watch_until is None:
            return
        if (self.discovery or {}).get('meters'):
            logging.info('[backup] Smart Meter retrouvé')
            self._meter_watch_until = None
        elif now >= self._meter_watch_until:
            logging.info('[backup] aucun Smart Meter %.0f min après le secours : synchroniser à son retour',
                         METER_WATCH / 60)
            self._meter_watch_until = None
        elif now >= self._meter_retry_at:
            self._meter_retry_at = now + METER_RETRY
            self._resync = True

    def _set_comm(self, ok, now):
        if self.comm_ok == ok:
            return
        self.comm_ok = ok
        if not ok:
            # Le lot nominal n'est pas parti (comm_ok = 0 envoyé par run_cycle à chaque échec)
            self.deadband.reset()   # au retour, tout sera renvoyé

    def _backoff_delay(self):
        if self.failures < BACKOFF_AFTER_FAILURES:
            return self.cycle
        factor = 2 ** (self.failures - BACKOFF_AFTER_FAILURES + 1)
        return min(self.cycle * factor, BACKOFF_MAX)
