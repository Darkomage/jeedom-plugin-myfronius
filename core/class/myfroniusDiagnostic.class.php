<?php
/* This file is part of Jeedom.
*
* Jeedom is free software: you can redistribute it and/or modify
* it under the terms of the GNU General Public License as published by
* the Free Software Foundation, either version 3 of the License, or
* (at your option) any later version.
*
* Jeedom is distributed in the hope that it will be useful,
* but WITHOUT ANY WARRANTY; without even the implied warranty of
* MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
* GNU General Public License for more details.
*
* You should have received a copy of the GNU General Public License
* along with Jeedom. If not, see <http://www.gnu.org/licenses/>.
*/

/**
 * Fichier de diagnostic (bouton de la configuration du plugin, servi par core/php/debugReport.php).
 *
 * Fonctions sans dépendance au core (testées par tests/php/test_diagnostic.php) :
 * - probeHost() : réponses brutes de la Solar API d'un hôte, requête par requête (code HTTP, durée,
 *   erreur), transport injectable ; un échec n'arrête pas la suite ;
 * - mask() : retire toute donnée sensible du rapport complet. Hôtes et IP remplacés par leur alias
 *   (host_1, wattpilot_1…), y compris dans le texte des réponses et des erreurs ; numéros de série
 *   et UniqueID remplacés par un hachage court (HMAC avec un sel propre à la box, jamais exporté) :
 *   deux appareils restent distinguables, le numéro ne peut pas être retrouvé ; mots de passe, clés,
 *   jetons et adresses MAC masqués. Lecture seule : aucune écriture Modbus ni ordre aux bornes.
 */
class myfroniusDiagnostic
{
    const MASK         = '<masqué>';
    const MASK_IP      = '<ip masquée>';
    const MASK_MAC     = '<mac masquée>';
    const MASK_IP_KEY  = 'ip_masquee';   // forme « clé d'hôte » (192_168_10_123) d'une IP inconnue
    const TIMEOUT      = 5;    // s par requête (connexion : 3 s)
    const TEXT_MAX     = 2000; // caractères gardés d'une réponse non JSON (page d'erreur HTML…)
    const SERIAL_MIN   = 6;    // longueur minimale d'un numéro recherché dans le texte libre

    /** Requêtes Solar API, chemin relatif à la racine de l'hôte. */
    const REQUESTS = [
        'api_version'    => 'solar_api/GetAPIVersion.cgi',
        'powerflow'      => 'solar_api/v1/GetPowerFlowRealtimeData.fcgi',
        'inverter_info'  => 'solar_api/v1/GetInverterInfo.cgi',
        'logger_info'    => 'solar_api/v1/GetLoggerInfo.cgi',
        'active_devices' => 'solar_api/v1/GetActiveDeviceInfo.cgi?DeviceClass=System',
        'meters'         => 'solar_api/v1/GetMeterRealtimeData.cgi?Scope=System',
        'storages'       => 'solar_api/v1/GetStorageRealtimeData.cgi?Scope=System',
    ];
    const INVERTER_REQUEST = 'solar_api/v1/GetInverterRealtimeData.cgi?Scope=Device&DeviceId=%s&DataCollection=CommonInverterData';

    /* Classement des clés (comparaison sur la clé en minuscules sans séparateurs, ou sur un de ses mots) */
    const HASH_KEYS     = ['serial', 'serialnumber', 'uniqueid', 'loggerid'];
    const SECRET_KEYS   = ['password', 'pass', 'passwd', 'pwd', 'apikey', 'token', 'secret', 'mac', 'macaddress'];
    const SECRET_TOKENS = ['password', 'pass', 'passwd', 'pwd', 'apikey', 'token', 'secret', 'mac'];
    const HOST_KEYS     = ['host', 'hosts', 'hostname', 'ip', 'ipaddress', 'extrahosts'];
    const HOST_TOKENS   = ['host', 'hosts', 'hostname', 'ip'];
    /** Clés jamais masquées malgré un mot d'hôte : rôle des hôtes (« main »/« extra », utile au support). */
    const PLAIN_KEYS    = ['role', 'hostrole'];

    /*     * *********************Interrogation des hôtes************************* */

    /** Transport réel : GET cURL, ne lève pas. Renvoie ['code' => int, 'body' => ?string, 'error' => string]. */
    public static function curlGet(string $url): array
    {
        $ch = curl_init($url);
        curl_setopt_array($ch, [
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_CONNECTTIMEOUT => 3,
            CURLOPT_TIMEOUT        => self::TIMEOUT,
            CURLOPT_FOLLOWLOCATION => false,
        ]);
        $body = curl_exec($ch);
        $err  = (string) curl_error($ch);
        $code = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
        curl_close($ch);
        return ['code' => $code, 'body' => $body === false ? null : (string) $body, 'error' => $err];
    }

    /** Racine HTTP d'un hôte (http:// ajouté si absent, même règle que FroniusSolarApi). */
    public static function rootUrl(string $host): string
    {
        $api = new FroniusSolarApi($host);
        return substr($api->getBaseUrl(), 0, -strlen('solar_api/v1/'));
    }

    /** Une requête : code HTTP, durée, erreur, réponse JSON décodée (ou début du texte reçu). */
    public static function request(callable $get, string $rootUrl, string $path): array
    {
        $start = microtime(true);
        try {
            $r = $get($rootUrl . $path);
        } catch (Throwable $e) {
            $r = ['code' => 0, 'body' => null, 'error' => $e->getMessage()];
        }
        $entry = [
            'request'     => $path,
            'http_code'   => (int) ($r['code'] ?? 0),
            'duration_ms' => (int) round((microtime(true) - $start) * 1000),
            'error'       => null,
        ];
        $error = trim((string) ($r['error'] ?? ''));
        $body  = $r['body'] ?? null;
        if ($error === '' && ($entry['http_code'] < 200 || $entry['http_code'] >= 300)) {
            $error = 'HTTP ' . $entry['http_code'];
        }
        if (is_string($body) && $body !== '') {
            $doc = json_decode($body, true);
            if (is_array($doc)) {
                $entry['response'] = $doc;
                if (isset($doc['Head']['Status']['Code'])) {
                    $entry['solar_api_status'] = (int) $doc['Head']['Status']['Code'];
                    if ($entry['solar_api_status'] !== 0 && $error === '') {
                        $error = 'Solar API : code ' . $entry['solar_api_status'];
                    }
                }
            } else {
                $entry['response_text'] = mb_substr(mb_convert_encoding($body, 'UTF-8', 'UTF-8'), 0, self::TEXT_MAX);
                if ($error === '') {
                    $error = 'réponse non JSON';
                }
            }
        }
        $entry['error'] = $error === '' ? null : $error;
        return $entry;
    }

    /**
     * Toutes les requêtes du diagnostic sur un hôte, puis CommonInverterData pour chaque DeviceId
     * de PowerFlow.Inverters. Deux échecs de connexion de suite (code 0) : hôte injoignable, les
     * requêtes suivantes ne sont pas tentées (rapport plus rapide), elles sont listées comme telles.
     */
    public static function probeHost(string $host, ?callable $get = null): array
    {
        $get      = $get ?? [self::class, 'curlGet'];
        $root     = self::rootUrl($host);
        $out      = [];
        $failures = 0;
        $run = function (string $name, string $path) use (&$out, &$failures, $get, $root) {
            if ($failures >= 2) {
                $out[$name] = ['request' => $path, 'skipped' => 'non tenté : hôte injoignable'];
                return;
            }
            $out[$name] = self::request($get, $root, $path);
            $failures   = $out[$name]['http_code'] === 0 ? $failures + 1 : 0;
        };
        foreach (self::REQUESTS as $name => $path) {
            $run($name, $path);
        }
        $inverters = $out['powerflow']['response']['Body']['Data']['Inverters'] ?? [];
        if (is_array($inverters)) {
            foreach (array_keys($inverters) as $deviceId) {
                $deviceId = (string) $deviceId;
                $run('inverter_' . preg_replace('/[^A-Za-z0-9]/', '_', $deviceId), sprintf(self::INVERTER_REQUEST, urlencode($deviceId)));
            }
        }
        return $out;
    }

    /**
     * Section « hosts » : chaque hôte Solar API sous son alias (host_1, host_2…) avec son rôle.
     * $hosts : sortie de myfronius::getSolarApiHosts().
     */
    public static function probeHosts(array $hosts, ?callable $get = null): array
    {
        $out = [];
        foreach (array_values($hosts) as $i => $h) {
            $out[] = [
                'alias'    => 'host_' . ($i + 1),
                'role'     => $h['role'] ?? 'extra',
                'requests' => self::probeHost((string) ($h['host'] ?? ''), $get),
            ];
        }
        return $out;
    }

    /**
     * Alias des hôtes : hôtes Solar API → host_N (ordre de getSolarApiHosts), bornes Wattpilot →
     * wattpilot_N. $chargerHosts : [logicalId => hôte]. Renvoie [hôte normalisé => alias].
     */
    public static function hostAliases(array $solarApiHosts, array $chargerHosts = []): array
    {
        $aliases = [];
        foreach (array_values($solarApiHosts) as $i => $h) {
            $key = self::normalizeHost((string) ($h['host'] ?? ''));
            if ($key !== '' && !isset($aliases[$key])) {
                $aliases[$key] = 'host_' . ($i + 1);
            }
        }
        $n = 0;
        foreach ($chargerHosts as $host) {
            $n++;
            $key = self::normalizeHost((string) $host);
            if ($key !== '' && !isset($aliases[$key])) {
                $aliases[$key] = 'wattpilot_' . $n;
            }
        }
        return $aliases;
    }

    /** Hôte nu en minuscules : sans schéma, chemin ni port. */
    public static function normalizeHost(string $host): string
    {
        $host = strtolower(trim($host));
        $host = preg_replace('#^[a-z][a-z0-9+.-]*://#', '', $host);
        $host = preg_replace('#[/?\#].*$#', '', $host);
        if (substr_count($host, ':') === 1) {
            $host = preg_replace('#:\d*$#', '', $host);
        }
        return trim($host, '[] ');
    }

    /*     * *********************Masquage************************* */

    /** Hachage court et stable d'un identifiant (HMAC-SHA256 avec le sel de la box). */
    public static function hashId($value, string $salt): string
    {
        return 'id_' . substr(hash_hmac('sha256', strtoupper(trim((string) $value)), $salt), 0, 10);
    }

    /** 'hash', 'secret', 'host' ou null selon le nom de la clé (insensible à la casse). */
    public static function keyClass($key): ?string
    {
        if (!is_string($key) || $key === '') {
            return null;
        }
        $norm = strtolower(preg_replace('/[^A-Za-z0-9]/', '', $key));
        if ($norm === '') {
            return null;
        }
        if (in_array($norm, self::PLAIN_KEYS, true)) {
            return null;
        }
        $tokens = array_map('strtolower', preg_split('/[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])/', $key, -1, PREG_SPLIT_NO_EMPTY));
        if (in_array($norm, self::HASH_KEYS, true) || strpos($norm, 'serial') !== false) {
            return 'hash';
        }
        if (in_array($norm, self::SECRET_KEYS, true) || array_intersect($tokens, self::SECRET_TOKENS)
            || preg_match('/password|secret|apikey|token/', $norm)) {
            return 'secret';
        }
        if (in_array($norm, self::HOST_KEYS, true) || array_intersect($tokens, self::HOST_TOKENS)) {
            return 'host';
        }
        return null;
    }

    /**
     * Rapport sans données sensibles. $hostAliases : sortie de hostAliases() ; $salt : sel propre à
     * la box (jamais exporté). Fonction pure.
     */
    public static function mask($data, array $hostAliases, string $salt)
    {
        $serials = [];
        self::collectSerials($data, null, $salt, $serials);
        // Plus long d'abord : 192.168.1.50 avant 192.168.1.5 (les bornes du motif évitent déjà la confusion)
        uksort($hostAliases, function ($a, $b) { return strlen($b) <=> strlen($a); });
        uksort($serials, function ($a, $b) { return strlen($b) <=> strlen($a); });
        // Forme « clé d'hôte » (192_168_10_122 : identifiants, host_key, eq_id) → même alias que l'hôte
        $keyAliases = [];
        foreach ($hostAliases as $host => $alias) {
            $hostKey = preg_replace('/[^a-z0-9]/', '_', strtolower((string) $host));
            if ($hostKey !== '' && !isset($keyAliases[$hostKey])) {
                $keyAliases[$hostKey] = $alias;
            }
        }
        uksort($keyAliases, function ($a, $b) { return strlen($b) <=> strlen($a); });
        $ctx = ['aliases' => $hostAliases, 'keyAliases' => $keyAliases, 'serials' => $serials, 'salt' => $salt];
        return self::maskNode($data, null, $ctx);
    }

    private static function collectSerials($node, $key, string $salt, array &$serials): void
    {
        if (is_array($node)) {
            foreach ($node as $k => $v) {
                self::collectSerials($v, $k, $salt, $serials);
            }
            return;
        }
        if ((is_string($node) || is_int($node)) && self::keyClass($key) === 'hash') {
            $value = trim((string) $node);
            if (strlen($value) >= self::SERIAL_MIN) {
                $serials[$value] = self::hashId($value, $salt);
            }
        }
    }

    private static function maskNode($node, $key, array $ctx)
    {
        $class = self::keyClass($key);
        if (is_array($node)) {
            if ($class === 'secret' && !empty($node)) {
                return self::MASK;
            }
            $out = [];
            foreach ($node as $k => $v) {
                $out[is_string($k) ? self::maskText($k, null, $ctx) : $k] = self::maskNode($v, $k, $ctx);
            }
            return $out;
        }
        if ($node === null || is_bool($node) || (is_string($node) && trim($node) === '')) {
            return $node;
        }
        switch ($class) {
            case 'hash':
                return self::hashId($node, $ctx['salt']);
            case 'secret':
                return self::MASK;
            case 'host':
                return self::maskHostValue((string) $node, $ctx);
        }
        return is_string($node) ? self::maskText($node, $key, $ctx) : $node;
    }

    /** Valeur d'une clé d'hôte (une ou plusieurs adresses) : alias connus, le reste masqué. */
    private static function maskHostValue(string $value, array $ctx): string
    {
        $parts = [];
        foreach (preg_split('/[\s,;]+/', $value, -1, PREG_SPLIT_NO_EMPTY) as $part) {
            $parts[] = $ctx['aliases'][self::normalizeHost($part)] ?? $ctx['keyAliases'][strtolower($part)] ?? self::MASK;
        }
        return implode(', ', $parts);
    }

    /** Texte libre (réponse brute, message d'erreur, valeur de commande…). */
    private static function maskText(string $text, $key, array $ctx): string
    {
        foreach ($ctx['serials'] as $serial => $hash) {
            $text = preg_replace('/(?<![A-Za-z0-9])' . preg_quote((string) $serial, '/') . '(?![A-Za-z0-9])/i', $hash, $text);
        }
        foreach ($ctx['aliases'] as $host => $alias) {
            $text = preg_replace('/(?<![\w.-])' . preg_quote((string) $host, '/') . '(?![\w-]|\.\w)/i', $alias, $text);
        }
        foreach ($ctx['keyAliases'] as $hostKey => $alias) {
            $text = preg_replace('/(?<![a-z0-9])' . preg_quote((string) $hostKey, '/') . '(?![a-z0-9])/i', $alias, $text);
        }
        $text = preg_replace('/(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:])/', self::MASK_MAC, $text);
        // Adresse IPv4 inconnue : masquée, sauf sous une clé de version (numéros à 4 champs). Forme
        // « clé d'hôte » (192_168_10_123 : logicalId, nom, log d'un hôte qui n'est plus configuré)
        // masquée aussi, après les alias des hôtes configurés (prioritaires).
        if (!is_string($key) || stripos($key, 'version') === false) {
            $octet = '(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)';
            $text  = preg_replace('/(?<![\d.])' . $octet . '(?:\.' . $octet . '){3}(?!\d|\.\d)/', self::MASK_IP, $text);
            $text  = preg_replace('/(?<![0-9])' . $octet . '(?:_' . $octet . '){3}(?![0-9])/', self::MASK_IP_KEY, $text);
        }
        return $text;
    }

    /*     * *********************Inventaire************************* */

    /**
     * Configuration d'un équipement pour le rapport : actions supplémentaires des charges résumées
     * (leurs options peuvent contenir un texte libre de l'utilisateur), le reste passera par mask().
     */
    public static function equipmentConfiguration(array $configuration): array
    {
        foreach ($configuration as $key => $value) {
            if (is_string($key) && strpos($key, 'actions_') === 0) {
                $list = is_array($value) ? $value : (json_decode((string) $value, true) ?: []);
                $configuration[$key] = ['count' => is_array($list) ? count($list) : 0];
            }
        }
        return $configuration;
    }
}
