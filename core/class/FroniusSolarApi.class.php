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
 * Client PHP minimal de la Fronius Solar API V1 (cURL).
 *
 * Utilisé uniquement côté Jeedom pour le test de connexion et la découverte quand le démon est
 * arrêté. Même contrat que le client Python : renvoie Body.Data déballé, lève une Exception si
 * Head.Status.Code ≠ 0. La découverte (discoverAll, onduleurs supplémentaires compris) reprend
 * exactement les règles de resources/demond/myfronius/discovery.py (comparées par
 * tests/test_php_discovery_sync.py).
 */
class FroniusSolarApi
{
    private $baseUrl;
    private $rootUrl;
    private $timeout;

    /** Index MPPT → [canal tension, canal courant] dans CommonInverterData. */
    const MPPT_KEYS = [
        1 => ['UDC', 'IDC'],
        2 => ['UDC_2', 'IDC_2'],
        3 => ['UDC_3', 'IDC_3'],
        4 => ['UDC_4', 'IDC_4'],
    ];

    public function __construct(string $host, int $timeout = 5)
    {
        $host = trim($host);
        if (stripos($host, 'http://') !== 0 && stripos($host, 'https://') !== 0) {
            $host = 'http://' . $host;
        }
        $this->rootUrl = rtrim($host, '/') . '/';
        $this->baseUrl = $this->rootUrl . 'solar_api/v1/';
        $this->timeout = $timeout;
    }

    public function getBaseUrl(): string
    {
        return $this->baseUrl;
    }

    /*     * *********************Bas niveau************************* */

    private function httpGet(string $url): string
    {
        $ch = curl_init($url);
        curl_setopt_array($ch, [
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_CONNECTTIMEOUT => $this->timeout,
            CURLOPT_TIMEOUT        => $this->timeout,
            CURLOPT_FOLLOWLOCATION => false,
        ]);
        $body = curl_exec($ch);
        $err  = curl_error($ch);
        $code = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
        curl_close($ch);
        if ($body === false || $err !== '') {
            throw new Exception(__('Onduleur injoignable', __FILE__) . ' (' . $url . ') : ' . $err);
        }
        if ($code === 404) {
            throw new Exception(__('Solar API indisponible (404). Sur GEN24, activez-la dans Communication > Solar API.', __FILE__));
        }
        if ($code < 200 || $code >= 300) {
            throw new Exception(__('Réponse HTTP inattendue', __FILE__) . ' ' . $code . ' (' . $url . ')');
        }
        return $body;
    }

    private function getJson(string $url): array
    {
        $doc = json_decode($this->httpGet($url), true);
        if (!is_array($doc)) {
            throw new Exception(__('Réponse non JSON de l\'onduleur', __FILE__) . ' (' . $url . ')');
        }
        return $doc;
    }

    private function getData(string $url): array
    {
        $doc    = $this->getJson($url);
        $status = $doc['Head']['Status'] ?? [];
        $code   = isset($status['Code']) ? (int) $status['Code'] : -1;
        if ($code !== 0) {
            $reason = $status['Reason'] ?? ($status['UserMessage'] ?? '');
            throw new Exception('Solar API erreur ' . $code . ' : ' . $reason . ' (' . $url . ')');
        }
        $data = $doc['Body']['Data'] ?? [];
        return is_array($data) ? $data : [];
    }

    /*     * *********************Requêtes************************* */

    public function apiVersion(): array
    {
        $doc = $this->getJson($this->rootUrl . 'solar_api/GetAPIVersion.cgi');
        if (!isset($doc['APIVersion'])) {
            throw new Exception(__('GetAPIVersion illisible', __FILE__));
        }
        return $doc;
    }

    public function powerFlow(): array
    {
        return $this->getData($this->baseUrl . 'GetPowerFlowRealtimeData.fcgi');
    }

    public function inverter(string $deviceId): array
    {
        return $this->getData($this->baseUrl . 'GetInverterRealtimeData.cgi?Scope=Device&DeviceId='
            . urlencode($deviceId) . '&DataCollection=CommonInverterData');
    }

    public function meters(): array
    {
        return $this->getData($this->baseUrl . 'GetMeterRealtimeData.cgi?Scope=System');
    }

    public function inverterInfo(): array
    {
        return $this->getData($this->baseUrl . 'GetInverterInfo.cgi');
    }

    public function loggerInfo(): array
    {
        $doc    = $this->getJson($this->baseUrl . 'GetLoggerInfo.cgi');
        $status = $doc['Head']['Status'] ?? [];
        if ((int) ($status['Code'] ?? -1) !== 0) {
            throw new Exception('Solar API erreur ' . ($status['Code'] ?? '?') . ' : ' . ($status['Reason'] ?? ''));
        }
        $info = $doc['Body']['LoggerInfo'] ?? [];
        return is_array($info) ? $info : [];
    }

    public function storages(): array
    {
        return $this->getData($this->baseUrl . 'GetStorageRealtimeData.cgi?Scope=System');
    }

    /*     * *********************Découverte************************* */

    private static function nodeValue($node)
    {
        if (is_array($node)) {
            return $node['Value'] ?? null;
        }
        return $node;
    }

    private static function presentChannels(array $data): array
    {
        $channels = [];
        foreach ($data as $key => $node) {
            if ($key === 'Details') {
                continue;
            }
            if ($key === 'DeviceStatus' || self::nodeValue($node) !== null) {
                $channels[] = $key;
            }
        }
        sort($channels);
        return $channels;
    }

    /**
     * Meter primaire : emplacement 0 (point d'injection) uniquement. Un meter côté conso (1) mesure
     * les charges et non l'échange réseau : import/export déduits de ∫p_grid par le démon (spec §3.4).
     */
    public static function primaryMeterId(array $meters): ?string
    {
        foreach ($meters as $deviceId => $meter) {
            if (isset($meter['Meter_Location_Current']) && (int) $meter['Meter_Location_Current'] === 0) {
                return (string) $deviceId;
            }
        }
        return null;
    }

    /** Appel optionnel : réponse, ou [] si la Solar API ou le transport échoue (journalisé si $label). */
    private static function safeCall(callable $call, ?string $label = null): array
    {
        try {
            return $call() ?: [];
        } catch (Exception $e) {
            if ($label !== null) {
                log::add('myfronius', 'warning', '[discovery] ' . $label . ' indisponible : ' . $e->getMessage());
            }
            return [];
        }
    }

    /** Batterie visible dans le PowerFlow d'un hôte : P_Akku non null ou un onduleur expose un SOC. */
    private static function hostBatteryPresent(array $powerFlow): bool
    {
        foreach ($powerFlow['Inverters'] ?? [] as $inv) {
            if (is_array($inv) && isset($inv['SOC'])) {
                return true;
            }
        }
        return isset($powerFlow['Site']['P_Akku']);
    }

    /**
     * Onduleurs d'un hôte : identité (GetInverterInfo), canaux présents et MPPT (CommonInverterData).
     * logicalId (eq_id) : inverter_<DeviceId> pour l'hôte principal (inchangé), inverter_<clé>_<DeviceId>
     * pour un hôte supplémentaire.
     */
    private static function hostInverters(FroniusSolarApi $api, array $pfInverters, array $infos, string $key, string $host, string $role): array
    {
        $entries = [];
        ksort($pfInverters, SORT_STRING);
        foreach ($pfInverters as $deviceId => $pfInv) {
            $deviceId = (string) $deviceId;
            $info     = $infos[$deviceId] ?? [];
            // CustomName = nom donné dans l'onduleur, pas le modèle (fourni par Modbus, démon)
            $customName = trim(html_entity_decode((string) ($info['CustomName'] ?? ''), ENT_QUOTES | ENT_HTML5, 'UTF-8'));
            $entry = [
                'eq_id'        => 'inverter_' . ($role === 'main' ? $deviceId : $key . '_' . $deviceId),
                'host_key'     => $key,
                'host_role'    => $role,
                'host'         => $host,
                'device_id'    => $deviceId,
                'device_type'  => isset($pfInv['DT']) ? (int) $pfInv['DT'] : null,
                'manufacturer' => 'Fronius',
                'model'        => null,
                'custom_name'  => $customName !== '' ? $customName : null,
                'serial'       => isset($info['UniqueID']) && (string) $info['UniqueID'] !== '' ? (string) $info['UniqueID'] : null,
                'pv_power'     => !empty($info['PVPower']) ? (int) $info['PVPower'] : null, // 0 sur GEN24 (invalide)
                'mppt'         => [],
                'channels'     => [],
            ];
            $label = 'onduleur ' . $deviceId . ($role === 'main' ? '' : ' (' . $key . ')');
            $data  = self::safeCall(function () use ($api, $deviceId) { return $api->inverter($deviceId); }, $label);
            $entry['channels'] = self::presentChannels($data);
            foreach (self::MPPT_KEYS as $index => $keys) {
                if (self::nodeValue($data[$keys[0]] ?? null) !== null && self::nodeValue($data[$keys[1]] ?? null) !== null) {
                    $entry['mppt'][] = $index;
                }
            }
            $entries[] = $entry;
        }
        return $entries;
    }

    private static function group(string $key, ?string $storageId = null, string $source = 'pf', array $controller = []): array
    {
        $details = $controller['Details'] ?? [];
        return [
            'eq_id'             => null,   // attribué par finalizeBattery (null s'il n'y a qu'un groupe en tout)
            'host_key'          => $key,
            'storage_id'        => $storageId,
            'source'            => $source,
            'manufacturer'      => $details['Manufacturer'] ?? null,
            'model'             => $details['Model'] ?? null,
            'serial'            => $details['Serial'] ?? null,
            'capacity_max'      => $controller['Capacity_Maximum'] ?? null,
            'capacity_designed' => $controller['DesignedCapacity'] ?? null,
        ];
    }

    /**
     * Groupes de batteries d'un hôte : un par contrôleur de stockage non vide (StorageId trié en
     * chaîne). Batterie visible au PowerFlow sans stockage exploitable : un groupe « pf ». Stockage
     * en échec alors que la découverte précédente de l'hôte ($previousGroups) avait des groupes
     * « storage » : ces groupes sont repris (mêmes eq_id). Renvoie [groupes, à redécouvrir].
     */
    private static function hostGroups(FroniusSolarApi $api, string $key, bool $batteryPresent, string $label,
                                       array $previousGroups = []): array
    {
        if (!$batteryPresent) {
            return [[], false];
        }
        try {
            $storages = $api->storages() ?: [];
        } catch (Exception $e) {
            log::add('myfronius', 'warning', '[discovery] stockage' . $label . ' indisponible : ' . $e->getMessage());
            $kept = array_values(array_filter($previousGroups, function ($group) {
                return is_array($group) && ($group['source'] ?? null) === 'storage';
            }));
            if ($kept) {
                log::add('myfronius', 'info', '[discovery] stockage' . $label . ' : ' . count($kept)
                    . ' groupe(s) de la découverte précédente repris');
                return [$kept, true];
            }
            $storages = [];
        }
        ksort($storages, SORT_STRING);
        $groups = [];
        foreach ($storages as $deviceId => $storage) {
            if (!empty($storage['Controller']) && is_array($storage['Controller'])) {
                $groups[] = self::group($key, (string) $deviceId, 'storage', $storage['Controller']);
            }
        }
        return [$groups ?: [self::group($key)], false];
    }

    /** Découverte d'hôte incomplète : aucun onduleur, ou aucun canal lu (onduleurs en veille). */
    public static function inverterEntriesIncomplete(array $inverters): bool
    {
        foreach ($inverters as $inv) {
            if (!empty($inv['channels'])) {
                return false;
            }
        }
        return true;
    }

    private static function sumKnown(array $values)
    {
        $known = array_filter($values, function ($v) { return $v !== null; });
        return $known ? array_sum($known) : null;
    }

    /**
     * Identifiants des groupes et agrégat du bloc battery (contrat de découverte, même règle que
     * _finalize_battery du démon). Groupes dans l'ordre des hôtes (principal d'abord) : le groupe
     * principal est le premier. eq_id battery_<clé>_<StorageId|pf> dès deux groupes, null sinon.
     */
    public static function finalizeBattery(array $battery, array $groups, bool $mainBattery): array
    {
        $groups = array_values($groups);
        foreach ($groups as $i => $group) {
            $storageId = $group['storage_id'] ?? null;
            $groups[$i]['eq_id'] = count($groups) >= 2
                ? 'battery_' . $group['host_key'] . '_' . ($storageId === null || $storageId === '' ? 'pf' : $storageId)
                : null;
        }
        $principal = $groups[0] ?? [];
        $complete  = !empty($groups);
        foreach ($groups as $group) {
            if (($group['capacity_max'] ?? null) === null && ($group['capacity_designed'] ?? null) === null) {
                $complete = false;
            }
        }
        return array_merge($battery, [
            'present'           => !empty($groups),
            'storage_ok'        => ($principal['source'] ?? null) === 'storage',
            'main_battery'      => $mainBattery,
            'storage_id'        => $principal['storage_id'] ?? null,
            'manufacturer'      => $principal['manufacturer'] ?? null,
            'model'             => $principal['model'] ?? null,
            'serial'            => $principal['serial'] ?? null,
            'capacity_max'      => self::sumKnown(array_column($groups, 'capacity_max')),
            'capacity_designed' => self::sumKnown(array_column($groups, 'capacity_designed')),
            // Chaque groupe a une capacité connue (max, sinon designed : pondération du SOC)
            'capacity_complete' => $complete,
            'principal'         => $principal['eq_id'] ?? null,
            'groups'            => $groups,
        ]);
    }

    /**
     * Part d'un hôte supplémentaire dans une découverte précédente : entrée hosts, onduleurs et
     * groupes (reprise quand l'hôte est injoignable).
     */
    public static function previousHostEntries(array $previous, string $key): array
    {
        $host = [];
        foreach ($previous['hosts'] ?? [] as $entry) {
            if (($entry['host_key'] ?? null) === $key) {
                $host = $entry;
            }
        }
        $inverters = array_values(array_filter($previous['inverters'] ?? [], function ($inv) use ($key) {
            return ($inv['host_role'] ?? '') === 'extra' && ($inv['host_key'] ?? null) === $key;
        }));
        $groups = array_values(array_filter($previous['battery']['groups'] ?? [], function ($group) use ($key) {
            return ($group['host_key'] ?? null) === $key;
        }));
        return ['host' => $host, 'inverters' => $inverters, 'groups' => $groups];
    }

    /**
     * Découverte d'un hôte supplémentaire : [entrée hosts, onduleurs, groupes]. Joignable mais
     * incomplet (aucun onduleur au PowerFlow, ou aucun canal lu) : traité comme injoignable
     * (reachable false, incomplete true) avec les entrées précédentes, ou à défaut ce qui a été vu ;
     * incomplete true aussi quand le stockage en échec est remplacé par les groupes précédents.
     */
    private static function discoverExtra(FroniusSolarApi $api, string $key, string $host, array $previous): array
    {
        $label = ' (' . $key . ')';
        try {
            $powerFlow = $api->powerFlow();
        } catch (Exception $e) {
            // Injoignable : entrées reprises de la découverte précédente (aucune s'il n'y en a pas)
            log::add('myfronius', 'warning', '[discovery] hôte ' . $key . ' injoignable : ' . $e->getMessage());
            $prev     = self::previousHostEntries($previous, $key);
            $prevHost = $prev['host'];
            if (!empty($prev['inverters']) || !empty($prev['groups'])) {
                log::add('myfronius', 'info', '[discovery] hôte ' . $key . ' : reprise de la découverte précédente ('
                    . count($prev['inverters']) . ' onduleur(s), ' . count($prev['groups']) . ' groupe(s))');
            }
            return [['host_key' => $key, 'role' => 'extra', 'reachable' => false, 'mode' => $prevHost['mode'] ?? null,
                     'powerflow_version' => $prevHost['powerflow_version'] ?? null, 'firmware' => $prevHost['firmware'] ?? null],
                    $prev['inverters'], $prev['groups']];
        }
        $infos  = self::safeCall(function () use ($api) { return $api->inverterInfo(); });
        $logger = self::safeCall(function () use ($api) { return $api->loggerInfo(); });
        $entry  = ['host_key' => $key, 'role' => 'extra', 'reachable' => true, 'mode' => $powerFlow['Site']['Mode'] ?? null,
                   'powerflow_version' => (int) ($powerFlow['Version'] ?? 0),
                   'firmware' => (string) ($logger['SWVersion'] ?? '') !== '' ? (string) $logger['SWVersion'] : null];
        $inverters = self::hostInverters($api, $powerFlow['Inverters'] ?? [], $infos, $key, $host, 'extra');
        $meters    = self::safeCall(function () use ($api) { return $api->meters(); });
        if ($meters) {
            log::add('myfronius', 'info', '[discovery] hôte ' . $key . ' : ' . count($meters) . ' compteur(s) ignoré(s) (réseau = hôte principal)');
        }
        $prev = self::previousHostEntries($previous, $key);
        [$groups, $retry] = self::hostGroups($api, $key, self::hostBatteryPresent($powerFlow), $label, $prev['groups']);
        if (self::inverterEntriesIncomplete($inverters)) {
            $entry['reachable']  = false;
            $entry['incomplete'] = true;
            if (!empty($prev['inverters']) || !empty($prev['groups'])) {
                $inverters = $prev['inverters'];
                $groups    = $prev['groups'];
                log::add('myfronius', 'info', '[discovery] hôte ' . $key . ' joignable mais découverte incomplète '
                    . '(onduleurs en veille) : reprise de la découverte précédente');
            }
        } elseif ($retry) {
            $entry['incomplete'] = true;
        }
        return [$entry, $inverters, $groups];
    }

    /**
     * Décrit l'installation (même structure et mêmes règles que discovery.py, contrat de découverte) :
     * site, compteurs et identité de l'hôte principal ; onduleurs et groupes de batteries de chaque
     * hôte. $hosts : sortie de myfronius::getSolarApiHosts(). $previousDiscovery : dernière découverte
     * (cache) dont on reprend les entrées d'un hôte supplémentaire injoignable. $clientFactory
     * (host, role) → FroniusSolarApi : tests ; défaut timeout 5 s (principal), 3 s (supplémentaires).
     * L'échec de l'hôte principal fait échouer la découverte.
     */
    public static function discoverAll(array $hosts, array $previousDiscovery = [], ?callable $clientFactory = null): array
    {
        $factory = $clientFactory ?? function (string $host, string $role) {
            return new FroniusSolarApi($host, $role === 'main' ? 5 : 3);
        };
        $mainHost = null;
        $extras   = [];
        foreach ($hosts as $entry) {
            if (($entry['role'] ?? '') === 'main' && $mainHost === null) {
                $mainHost = (string) $entry['host'];
            } elseif (($entry['role'] ?? '') === 'extra') {
                $extras[] = (string) $entry['host'];
            }
        }
        if ($mainHost === null || trim($mainHost) === '') {
            throw new Exception(__('Adresse de l\'onduleur non configurée (Plugins → MyFronius → Configuration)', __FILE__));
        }
        $api       = $factory($mainHost, 'main');
        $powerFlow = $api->powerFlow();
        $site      = $powerFlow['Site'] ?? [];
        $mainKey   = myfronius::hostKey($mainHost);

        $result = [
            'site' => [
                'mode'              => $site['Mode'] ?? null,
                'powerflow_version' => (int) ($powerFlow['Version'] ?? 0),
                'meter_location'    => $site['Meter_Location'] ?? null,
            ],
            'hosts'         => [],
            'battery'       => [
                'present'           => false,
                'storage_ok'        => false,
                'storage_id'        => null,
                'manufacturer'      => null,
                'model'             => null,
                'serial'            => null,
                'capacity_max'      => null,
                'capacity_designed' => null,
            ],
            'inverters'     => [],
            'meters'        => [],
            'primary_meter' => null,
        ];

        // Infos statiques optionnelles (datalogger muet : sans importance)
        $infos  = self::safeCall(function () use ($api) { return $api->inverterInfo(); });
        $logger = self::safeCall(function () use ($api) { return $api->loggerInfo(); });
        if ($logger) {
            $result['site']['firmware']  = (string) ($logger['SWVersion'] ?? '');
            $result['site']['product']   = (string) ($logger['ProductID'] ?? '');
            $result['site']['logger_id'] = (string) ($logger['UniqueID'] ?? '');
        }
        $result['hosts'][] = ['host_key' => $mainKey, 'role' => 'main', 'reachable' => true, 'mode' => $site['Mode'] ?? null,
                              'powerflow_version' => $result['site']['powerflow_version'],
                              'firmware' => (string) ($logger['SWVersion'] ?? '') !== '' ? (string) $logger['SWVersion'] : null];

        $result['inverters'] = self::hostInverters($api, $powerFlow['Inverters'] ?? [], $infos, $mainKey, $mainHost, 'main');

        $meters = self::safeCall(function () use ($api) { return $api->meters(); }, 'compteurs');
        ksort($meters, SORT_STRING);
        foreach ($meters as $deviceId => $meter) {
            $details = $meter['Details'] ?? [];
            $result['meters'][] = [
                'device_id'    => (string) $deviceId,
                'manufacturer' => $details['Manufacturer'] ?? null,
                'model'        => $details['Model'] ?? null,
                'serial'       => $details['Serial'] ?? null,
                'location'     => isset($meter['Meter_Location_Current']) ? (int) $meter['Meter_Location_Current'] : null,
                'channels'     => self::presentChannels($meter),
            ];
        }
        $result['primary_meter'] = self::primaryMeterId($meters);
        if ($result['primary_meter'] === null && in_array(1, array_column($result['meters'], 'location'), true)) {
            log::add('myfronius', 'info', '[discovery] meter côté conso (emplacement 1) : import/export déduits de ∫p_grid');
        }

        // Groupes de batteries : hôte principal, puis chaque hôte supplémentaire (compteurs ignorés)
        $previousMain = array_values(array_filter($previousDiscovery['battery']['groups'] ?? [], function ($group) use ($mainKey) {
            return is_array($group) && ($group['host_key'] ?? null) === $mainKey;
        }));
        [$groups, $retry] = self::hostGroups($api, $mainKey, self::hostBatteryPresent($powerFlow), '', $previousMain);
        if ($retry) {
            $result['hosts'][0]['incomplete'] = true;
        }
        $mainBattery = !empty($groups);
        foreach ($extras as $host) {
            [$entry, $inverters, $extraGroups] = self::discoverExtra($factory($host, 'extra'), myfronius::hostKey($host), $host, $previousDiscovery);
            $result['hosts'][]   = $entry;
            $result['inverters'] = array_merge($result['inverters'], $inverters);
            $groups              = array_merge($groups, $extraGroups);
        }
        $result['battery'] = self::finalizeBattery($result['battery'], $groups, $mainBattery);

        log::add('myfronius', 'info', '[discovery] mode=' . $result['site']['mode'] . ' onduleurs='
            . implode(',', array_column($result['inverters'], 'eq_id')) . ' groupes=' . count($groups)
            . ' hôtes=' . implode(',', array_map(function ($h) {
                return $h['host_key'] . ':' . $h['role'] . ($h['reachable'] ? '' : ':injoignable')
                    . (!empty($h['incomplete']) ? ':incomplet' : '');
            }, $result['hosts'])));
        return $result;
    }
}
