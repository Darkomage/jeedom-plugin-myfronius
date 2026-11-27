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
Découverte de la structure réelle de l'installation.

Interroge une fois les quatre requêtes et décrit ce qui existe vraiment (onduleurs, entrées MPPT
non nulles, compteurs et leur emplacement, stockage exploitable ou non), pour l'hôte principal et
pour chaque hôte Solar API supplémentaire (onduleurs et groupes de batteries seulement). Le résultat
est un dict sérialisable envoyé à Jeedom (clé ``_discovery``) pour créer les équipements et
uniquement les commandes dont les canaux existent.
"""

import copy
import html
import logging

from .hosts import host_key
from .solar_api import SolarApiError

# Index MPPT -> (canal tension, canal courant) dans CommonInverterData
MPPT_KEYS = {
    1: ('UDC', 'IDC'),
    2: ('UDC_2', 'IDC_2'),
    3: ('UDC_3', 'IDC_3'),
    4: ('UDC_4', 'IDC_4'),
}


def _value(node):
    """Extrait la valeur d'un noeud CommonInverterData ({"Unit":..,"Value":..}) ou d'un scalaire."""
    if isinstance(node, dict):
        return node.get('Value')
    return node


def _present_channels(data):
    """Liste des canaux dont la valeur n'est pas null (hors Details)."""
    channels = []
    for key, node in (data or {}).items():
        if key == 'Details':
            continue
        if key == 'DeviceStatus':
            channels.append(key)
            continue
        if _value(node) is not None:
            channels.append(key)
    return sorted(channels)


def _to_int(value, default=None):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def primary_meter_id(meters):
    """DeviceId du meter primaire : emplacement 0 (point d'injection) uniquement.

    Un meter côté conso (1) mesure les charges et non l'échange réseau : il ne sert pas à
    import/export, déduits alors de ∫p_grid (spec §3.4).
    """
    for device_id, meter in (meters or {}).items():
        if _to_int((meter or {}).get('Meter_Location_Current')) == 0:
            return str(device_id)
    return None


def _safe_call(label, func):
    """Appelle func() ; renvoie {} et journalise si la Solar API ou le transport échoue."""
    try:
        return func() or {}
    except SolarApiError as exc:
        logging.warning('[discovery] %s indisponible (code %s): %s', label, exc.code, exc.reason)
    except Exception as exc:  # transport (timeout, DNS, refus de connexion...)
        logging.warning('[discovery] %s injoignable: %s', label, exc)
    return {}


def _host_battery_present(power_flow):
    """Batterie visible dans le PowerFlow d'un hôte : P_Akku non null ou un onduleur expose un SOC."""
    site = power_flow.get('Site') or {}
    pf_inverters = power_flow.get('Inverters') or {}
    has_soc = any(isinstance(inv, dict) and inv.get('SOC') is not None for inv in pf_inverters.values())
    return site.get('P_Akku') is not None or has_soc


def _host_inverters(client, pf_inverters, infos, key, host, role):
    """Onduleurs d'un hôte : identité (GetInverterInfo), canaux présents et MPPT (CommonInverterData).

    logicalId (``eq_id``) : ``inverter_<DeviceId>`` pour l'hôte principal (inchangé),
    ``inverter_<clé>_<DeviceId>`` pour un hôte supplémentaire.
    """
    entries = []
    for device_id, pf_inv in sorted((pf_inverters or {}).items(), key=lambda kv: str(kv[0])):
        info = (infos or {}).get(str(device_id)) or {}
        label = 'onduleur ' + str(device_id) + ('' if role == 'main' else ' (' + key + ')')
        entry = {
            'eq_id': 'inverter_' + (str(device_id) if role == 'main' else key + '_' + str(device_id)),
            'host_key': key,
            'host_role': role,
            'host': host,
            'device_id': str(device_id),
            'device_type': _to_int((pf_inv or {}).get('DT')),
            'manufacturer': 'Fronius',
            # CustomName = nom donné dans l'onduleur, pas le modèle (fourni par Modbus, core.py)
            'model': None,
            'custom_name': html.unescape(str(info.get('CustomName') or '')).strip() or None,
            'serial': str(info.get('UniqueID') or '') or None,
            'pv_power': _to_int(info.get('PVPower')) or None,  # 0 sur GEN24 (invalide)
            'mppt': [],
            'channels': [],
        }
        data = _safe_call(label, lambda: client.inverter(device_id))
        entry['channels'] = _present_channels(data)
        for index, (u_key, i_key) in MPPT_KEYS.items():
            if _value(data.get(u_key)) is not None and _value(data.get(i_key)) is not None:
                entry['mppt'].append(index)
        entries.append(entry)
    return entries


def _group(key, storage_id=None, source='pf', controller=None):
    controller = controller or {}
    details = controller.get('Details') or {}
    return {
        'eq_id': None,  # attribué par _finalize_battery (null s'il n'y a qu'un groupe en tout)
        'host_key': key,
        'storage_id': storage_id,
        'source': source,
        'manufacturer': details.get('Manufacturer'),
        'model': details.get('Model'),
        'serial': details.get('Serial'),
        'capacity_max': controller.get('Capacity_Maximum'),
        'capacity_designed': controller.get('DesignedCapacity'),
    }


def _host_groups(client, key, battery_present, label, previous_groups=None):
    """Groupes de batteries d'un hôte : un par contrôleur de stockage (StorageId trié en chaîne).

    Batterie visible dans le PowerFlow mais aucun stockage exploitable : un groupe ``pf`` (issu du
    seul PowerFlow, sans StorageId). Stockage en échec alors que la découverte précédente de l'hôte
    (``previous_groups``) avait des groupes ``storage`` : ces groupes sont repris (mêmes eq_id).
    Renvoie ``(groupes, à redécouvrir)``.
    """
    if not battery_present:
        return [], False
    try:
        storages = client.storages() or {}
    except Exception as exc:  # Solar API ou transport
        if isinstance(exc, SolarApiError):
            logging.warning('[discovery] stockage%s indisponible (code %s): %s', label, exc.code, exc.reason)
        else:
            logging.warning('[discovery] stockage%s injoignable: %s', label, exc)
        kept = [copy.deepcopy(g) for g in previous_groups or []
                if isinstance(g, dict) and g.get('source') == 'storage']
        if kept:
            logging.info('[discovery] stockage%s : %d groupe(s) de la découverte précédente repris, '
                         'nouvelle découverte à planifier', label, len(kept))
            return kept, True
        storages = {}
    groups = []
    for device_id, storage in sorted(storages.items(), key=lambda kv: str(kv[0])):
        controller = (storage or {}).get('Controller') or {}
        if controller:
            groups.append(_group(key, str(device_id), 'storage', controller))
    return groups or [_group(key)], False


def _sum_known(values):
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _finalize_battery(battery, groups, main_battery):
    """Identifiants des groupes et agrégat du bloc battery (contrat de découverte partagé PHP).

    Groupes dans l'ordre des hôtes (principal d'abord) : le groupe principal est donc le premier
    (premier groupe de l'hôte principal, sinon du premier hôte supplémentaire qui en a un).
    """
    if len(groups) >= 2:
        for group in groups:
            group['eq_id'] = 'battery_%s_%s' % (group['host_key'], group['storage_id'] or 'pf')
    else:
        for group in groups:
            group['eq_id'] = None
    principal = groups[0] if groups else {}
    capacity_max = [g.get('capacity_max') for g in groups]
    capacity_designed = [g.get('capacity_designed') for g in groups]
    battery.update({
        'present': bool(groups),
        'storage_ok': principal.get('source') == 'storage',
        'main_battery': main_battery,
        'storage_id': principal.get('storage_id'),
        'manufacturer': principal.get('manufacturer'),
        'model': principal.get('model'),
        'serial': principal.get('serial'),
        'capacity_max': _sum_known(capacity_max),
        'capacity_designed': _sum_known(capacity_designed),
        # Chaque groupe a une capacité connue (max, sinon designed : pondération du SOC, spec §4.5)
        'capacity_complete': bool(groups) and all(m is not None or d is not None
                                                  for m, d in zip(capacity_max, capacity_designed)),
        'principal': principal.get('eq_id'),
        'groups': groups,
    })


def _quiet_call(func):
    """Appel optionnel sans journalisation d'échec (compteurs d'un hôte supplémentaire)."""
    try:
        return func() or {}
    except Exception:
        return {}


def _incomplete(inverters):
    """Découverte d'hôte incomplète : aucun onduleur, ou aucun canal lu (onduleurs en veille)."""
    return not any(inv.get('channels') for inv in inverters)


def _discover_extra(key, host, client, previous):
    """Découverte d'un hôte supplémentaire : (entrée hosts, onduleurs, groupes).

    PowerFlow injoignable : entrées reprises de la dernière découverte réussie de cet hôte
    (``previous``), ou rien s'il n'y en a pas. Joignable mais incomplet (aucun onduleur au
    PowerFlow, ou aucun canal lu) : traité comme injoignable (``reachable`` False, ``incomplete``
    True) avec les entrées précédentes, ou à défaut ce qui a été vu. ``incomplete`` True aussi
    quand le stockage en échec est remplacé par les groupes précédents : redécouverte à planifier.
    """
    label = ' (' + key + ')'
    prev = copy.deepcopy((previous or {}).get(key) or {})
    try:
        power_flow = client.power_flow() or {}
    except SolarApiError as exc:
        logging.warning('[discovery] hôte %s : PowerFlow indisponible (code %s): %s', key, exc.code, exc.reason)
        power_flow = None
    except Exception as exc:  # transport (timeout, DNS, refus de connexion...)
        logging.warning('[discovery] hôte %s injoignable: %s', key, exc)
        power_flow = None

    if power_flow is None:
        prev_host = prev.get('host') or {}
        entry = {'host_key': key, 'role': 'extra', 'reachable': False, 'mode': prev_host.get('mode'),
                 'powerflow_version': prev_host.get('powerflow_version'), 'firmware': prev_host.get('firmware')}
        inverters = prev.get('inverters') or []
        groups = prev.get('groups') or []
        if prev:
            logging.info('[discovery] hôte %s : reprise de la dernière découverte (%d onduleur(s), %d groupe(s))',
                         key, len(inverters), len(groups))
        return entry, inverters, groups

    site = power_flow.get('Site') or {}
    infos = _safe_call('GetInverterInfo' + label, getattr(client, 'inverter_info', lambda: {}))
    logger = _safe_call('GetLoggerInfo' + label, getattr(client, 'logger_info', lambda: {}))
    entry = {'host_key': key, 'role': 'extra', 'reachable': True, 'mode': site.get('Mode'),
             'powerflow_version': _to_int(power_flow.get('Version'), 0),
             'firmware': str(logger.get('SWVersion') or '') or None}
    inverters = _host_inverters(client, power_flow.get('Inverters'), infos, key, host, 'extra')
    meters = _quiet_call(getattr(client, 'meters', lambda: {}))
    if meters:
        logging.info('[discovery] hôte %s : %d compteur(s) ignoré(s) (réseau = hôte principal)', key, len(meters))
    groups, retry = _host_groups(client, key, _host_battery_present(power_flow), label, prev.get('groups'))
    if _incomplete(inverters):
        entry.update(reachable=False, incomplete=True)
        if prev.get('inverters') or prev.get('groups'):
            inverters, groups = prev.get('inverters') or [], prev.get('groups') or []
            logging.info('[discovery] hôte %s joignable mais découverte incomplète (onduleurs en veille) : '
                         'reprise de la dernière découverte (%d onduleur(s), %d groupe(s))',
                         key, len(inverters), len(groups))
        else:
            logging.info('[discovery] hôte %s joignable mais découverte incomplète (onduleurs en veille)', key)
    elif retry:
        entry['incomplete'] = True
    return entry, inverters, groups


def discover(client, extras=None, previous=None, main_host='', previous_discovery=None):
    """Renvoie la description de l'installation (voir spec section 4 et contrat de découverte).

    ``extras`` : hôtes Solar API supplémentaires ``[(clé, hôte, client), …]`` ; ``previous`` :
    dernières découvertes réussies par hôte supplémentaire ``{clé: {'host', 'inverters', 'groups'}}``
    (voir :func:`discovery_by_host`). ``previous_discovery`` : découverte précédente complète (en
    mémoire du démon), dont les groupes ``storage`` de l'hôte principal sont repris si son stockage
    ne répond pas. Site, compteurs et identité restent ceux de l'hôte principal.
    """
    power_flow = client.power_flow()
    site = power_flow.get('Site') or {}
    pf_inverters = power_flow.get('Inverters') or {}
    main_raw = main_host or getattr(client, 'host', '') or ''
    main_key = host_key(main_raw)

    result = {
        'site': {
            'mode': site.get('Mode'),
            'powerflow_version': _to_int(power_flow.get('Version'), 0),
            'meter_location': site.get('Meter_Location'),
        },
        'hosts': [],
        'battery': {
            'present': False,
            'storage_ok': False,
            'storage_id': None,
            'manufacturer': None,
            'model': None,
            'serial': None,
            'capacity_max': None,
            'capacity_designed': None,
        },
        'inverters': [],
        'meters': [],
        'primary_meter': None,
    }

    # --- Batterie : présente si P_Akku non null ou si un onduleur expose un SOC ---------------
    main_battery_present = _host_battery_present(power_flow)

    # --- Infos statiques (optionnelles) : GetInverterInfo, GetLoggerInfo -----------------------
    infos = _safe_call('GetInverterInfo', getattr(client, 'inverter_info', lambda: {}))
    logger = _safe_call('GetLoggerInfo', getattr(client, 'logger_info', lambda: {}))
    if logger:
        result['site']['firmware'] = str(logger.get('SWVersion') or '')
        result['site']['product'] = str(logger.get('ProductID') or '')
        result['site']['logger_id'] = str(logger.get('UniqueID') or '')
    result['hosts'].append({
        'host_key': main_key, 'role': 'main', 'reachable': True, 'mode': site.get('Mode'),
        'powerflow_version': result['site']['powerflow_version'],
        'firmware': str(logger.get('SWVersion') or '') or None,
    })

    # --- Onduleurs ----------------------------------------------------------------------------
    result['inverters'] = _host_inverters(client, pf_inverters, infos, main_key, main_raw, 'main')

    # --- Compteurs ----------------------------------------------------------------------------
    meters = _safe_call('compteurs', client.meters)
    for device_id, meter in sorted(meters.items(), key=lambda kv: str(kv[0])):
        meter = meter or {}
        details = meter.get('Details') or {}
        result['meters'].append({
            'device_id': str(device_id),
            'manufacturer': details.get('Manufacturer'),
            'model': details.get('Model'),
            'serial': details.get('Serial'),
            'location': _to_int(meter.get('Meter_Location_Current')),
            'channels': _present_channels(meter),
        })
    result['primary_meter'] = primary_meter_id(meters)
    if result['primary_meter'] is None and any(m['location'] == 1 for m in result['meters']):
        logging.info('[discovery] meter côté conso (emplacement 1) : import/export déduits de ∫p_grid')

    # --- Stockage : groupes de batteries de l'hôte principal --------------------------------------
    previous_main = [g for g in ((previous_discovery or {}).get('battery') or {}).get('groups') or []
                     if isinstance(g, dict) and g.get('host_key') == main_key]
    groups, retry = _host_groups(client, main_key, main_battery_present, '', previous_main)
    if retry:
        result['hosts'][0]['incomplete'] = True
    main_battery = bool(groups)

    # --- Hôtes supplémentaires (onduleurs et groupes ; compteurs ignorés) -----------------------
    for key, host, extra_client in extras or []:
        entry, inverters, extra_groups = _discover_extra(key, host, extra_client, previous)
        result['hosts'].append(entry)
        result['inverters'].extend(inverters)
        groups.extend(extra_groups)

    _finalize_battery(result['battery'], groups, main_battery)

    logging.info('[discovery] mode=%s version=%s onduleurs=%s meters=%s primaire=%s batterie=%s stockage=%s '
                 'hôtes=%s groupes=%s',
                 result['site']['mode'], result['site']['powerflow_version'],
                 [i['device_id'] if i['host_role'] == 'main' else i['eq_id'] for i in result['inverters']],
                 [m['device_id'] for m in result['meters']], result['primary_meter'],
                 result['battery']['present'], result['battery']['storage_ok'],
                 ['%s:%s%s%s' % (h['host_key'], h['role'], '' if h['reachable'] else ':injoignable',
                                 ':incomplet' if h.get('incomplete') else '')
                  for h in result['hosts']],
                 ['%s(%s)' % (g['eq_id'] or 'battery', g['source']) for g in groups])
    return result


def discovery_by_host(result):
    """Part de chaque hôte supplémentaire joignable dans une découverte (même forme que ``previous``).

    Persistée par le démon pour reprendre les entrées d'un hôte injoignable à la découverte suivante.
    """
    parts = {}
    inverters = (result or {}).get('inverters') or []
    groups = ((result or {}).get('battery') or {}).get('groups') or []
    for host in (result or {}).get('hosts') or []:
        if host.get('role') != 'extra' or not host.get('reachable'):
            continue
        key = host.get('host_key')
        parts[key] = copy.deepcopy({
            'host': host,
            'inverters': [i for i in inverters if i.get('host_role') == 'extra' and i.get('host_key') == key],
            'groups': [g for g in groups if g.get('host_key') == key],
        })
    return parts
