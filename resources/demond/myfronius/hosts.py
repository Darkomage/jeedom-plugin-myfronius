"""Hôtes Solar API supplémentaires : clé d'hôte (identifiants) et lecture de la liste passée au démon."""
import re


def _normalize(host):
    """Hôte sans espaces, schéma http(s):// ni '/' final (casse conservée)."""
    return re.sub(r'^https?://', '', (host or '').strip(), flags=re.IGNORECASE).rstrip('/')


def host_key(host):
    """Clé d'hôte : normalisée en minuscules, caractères hors [a-z0-9] remplacés par '_'."""
    return re.sub(r'[^a-z0-9]', '_', _normalize(host).lower())


def parse_extra_hosts(value, main_host=''):
    """Hôtes supplémentaires normalisés, dans l'ordre ; vides, doublons et hôte principal retirés."""
    seen = {_normalize(main_host).lower()}
    hosts = []
    for item in re.split(r'[\s,;]+', value or ''):
        host = _normalize(item)
        if host and host.lower() not in seen:
            seen.add(host.lower())
            hosts.append(host)
    return hosts
