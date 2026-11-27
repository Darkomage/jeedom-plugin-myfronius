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
 * Génère et renvoie EN TÉLÉCHARGEMENT (Content-Disposition) le fichier de diagnostic du plugin :
 * environnement, découverte enregistrée, réponses brutes de la Solar API de chaque hôte
 * (myfronius::getSolarApiHosts) et inventaire des équipements, sans aucune donnée sensible
 * (myfroniusDiagnostic::mask). Lecture seule : aucune écriture Modbus, aucun ordre aux bornes.
 *
 * Endpoint HTTP dédié appelé par un POST de formulaire caché (et non AJAX + Blob) : la CSP de
 * Jeedom bloque les URL blob:. Les paramètres sont ceux enregistrés (aucun champ du formulaire).
 */

require_once dirname(__FILE__) . '/../../../../core/php/core.inc.php';
require_once dirname(__FILE__) . '/myfronius.inc.php';
require_once dirname(__FILE__) . '/../class/myfronius.class.php';
include_file('core', 'authentification', 'php');

if (!isConnect('admin')) {
    http_response_code(401);
    die('401 - Accès non autorisé');
}
// Requêtes vers les onduleurs : libère la session pour ne pas bloquer l'interface pendant ce temps
if (session_status() === PHP_SESSION_ACTIVE) {
    session_write_close();
}

/** Version de Python 3 et modules utiles au démon présents (best-effort, null si indisponible). */
function myfroniusDiagPython(): ?array
{
    if (!function_exists('exec')) {
        return null;
    }
    $script = 'import sys, importlib.util as u; print(sys.version.split()[0]); '
            . 'print(" ".join(m for m in ("requests", "bcrypt", "serial", "pyudev") if u.find_spec(m)))';
    $out = [];
    $rc  = 1;
    @exec('python3 -c ' . escapeshellarg($script) . ' 2>&1', $out, $rc);
    if ($rc !== 0 || !isset($out[0])) {
        return null;
    }
    return ['version' => trim($out[0]), 'modules' => isset($out[1]) ? preg_split('/\s+/', trim($out[1]), -1, PREG_SPLIT_NO_EMPTY) : []];
}

try {
    $hosts = myfronius::getSolarApiHosts();
    // ~8 requêtes de 5 s au plus par hôte, plus la lecture Modbus
    set_time_limit(30 + 60 * max(1, count($hosts)));

    // Sel du hachage des numéros de série : propre à la box, stable d'un rapport à l'autre, jamais exporté
    $salt = (string) config::byKey('diagnostic_salt', 'myfronius', '');
    if ($salt === '') {
        $salt = bin2hex(random_bytes(16));
        config::save('diagnostic_salt', $salt, 'myfronius');
    }

    $logLevel = log::getLogLevel('myfronius');
    $logNames = ['100' => 'debug', '200' => 'info', '250' => 'notice', '300' => 'warning', '400' => 'error', '500' => 'critical', '1000' => 'none'];
    $modbusEnabled = (int) config::byKey('modbus_enabled', 'myfronius', 0) === 1;

    $meta = [
        'generated_at'   => date('c'),
        'plugin_version' => myfronius::getPluginVersion(),
        'jeedom_version' => jeedom::version(),
        'hardware'       => jeedom::getHardwareName(),
        'php_version'    => PHP_VERSION,
        'python'         => myfroniusDiagPython(),
        'timezone'       => date_default_timezone_get(),
        'daemon'         => myfronius::deamon_info() + [
            'auto_mode' => (int) config::byKey('deamonAutoMode', 'myfronius', 1),
        ],
        'config'         => [
            'cycle'            => config::byKey('cycle', 'myfronius', ''),
            'socketport'       => config::byKey('socketport', 'myfronius', ''),
            'cmd_mode_default' => config::byKey('cmd_mode_default', 'myfronius', ''),
            'ev_hold_delay'    => config::byKey('ev_hold_delay', 'myfronius', ''),
            'modbus_enabled'   => config::byKey('modbus_enabled', 'myfronius', ''),
            'modbus_port'      => config::byKey('modbus_port', 'myfronius', ''),
            'modbus_unit'      => config::byKey('modbus_unit', 'myfronius', ''),
            'history_defaults' => config::byKey('history_defaults', 'myfronius', ''),
            'api_mode'         => config::byKey('api::myfronius::mode', 'core', 'enable'),
            'log_level'        => $logNames[(string) $logLevel] ?? (string) $logLevel,
        ],
        'solar_api_count' => count($hosts),
    ];

    $discovery = json_decode((string) config::byKey('discovery', 'myfronius', ''), true);

    $probe = myfroniusDiagnostic::probeHosts($hosts);

    // Lecture Modbus seule (même lecture que le bouton « Tester Modbus »), sur l'onduleur principal
    $modbus = ['enabled' => $modbusEnabled];
    $mainHost = '';
    foreach ($hosts as $h) {
        if ($h['role'] === 'main') {
            $mainHost = $h['host'];
        }
    }
    if ($modbusEnabled && $mainHost !== '') {
        $port  = (int) config::byKey('modbus_port', 'myfronius', 502);
        $unit  = (int) config::byKey('modbus_unit', 'myfronius', 1);
        $start = microtime(true);
        try {
            $modbus['probe'] = (new FroniusModbus($mainHost, $port > 0 ? $port : 502, $unit > 0 ? $unit : 1))->probe();
            $modbus['error'] = null;
        } catch (Throwable $e) {
            $modbus['error'] = $e->getMessage();
        }
        $modbus['duration_ms'] = (int) round((microtime(true) - $start) * 1000);
    }

    // Inventaire des équipements ; adresses des bornes relevées pour leur alias
    $equipments   = [];
    $chargerHosts = [];
    foreach (eqLogic::byType('myfronius') as $eq) {
        $configuration = $eq->getConfiguration();
        $configuration = is_array($configuration) ? $configuration : [];
        if (($configuration['type'] ?? '') === 'charger') {
            $chargerHosts[$eq->getLogicalId()] = (string) ($configuration['host'] ?? '');
        }
        $commands = [];
        foreach (($eq->getCmd() ?: []) as $cmd) {
            $entry = [
                'logicalId' => $cmd->getLogicalId(),
                'type'      => $cmd->getType(),
                'subType'   => $cmd->getSubType(),
                'unite'     => $cmd->getUnite(),
            ];
            if ($cmd->getType() === 'info') {
                try {
                    $entry['value'] = $cmd->execCmd();
                } catch (Throwable $e) {
                    $entry['value'] = null;
                }
                $entry['valueDate'] = $cmd->getValueDate();
            }
            $commands[] = $entry;
        }
        $equipments[] = [
            'id'            => (int) $eq->getId(),
            'type'          => $configuration['type'] ?? '',
            'logicalId'     => $eq->getLogicalId(),
            'isEnable'      => (int) $eq->getIsEnable(),
            'configuration' => myfroniusDiagnostic::equipmentConfiguration($configuration),
            'commands'      => $commands,
        ];
    }

    $report = myfroniusDiagnostic::mask([
        'meta'       => $meta,
        'discovery'  => $discovery,
        'hosts'      => $probe,
        'modbus'     => $modbus,
        'equipments' => $equipments,
    ], myfroniusDiagnostic::hostAliases($hosts, $chargerHosts), $salt);

    $reportStr = json_encode($report, JSON_PRETTY_PRINT | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE);
    if ($reportStr === false) {
        throw new Exception('encodage JSON impossible : ' . json_last_error_msg());
    }
    $filename = 'myfronius-diagnostic_' . date('Y-m-d_H-i-s') . '.json';
    log::add('myfronius', 'info', '[diagnostic] fichier généré (' . count($hosts) . ' hôte(s) Solar API, ' . count($equipments) . ' équipement(s))');

    header('Content-Type: application/octet-stream; charset=utf-8');
    header('Content-Disposition: attachment; filename="' . $filename . '"');
    header('Content-Length: ' . strlen($reportStr));
    header('Cache-Control: no-store');
    echo $reportStr;
    exit;

} catch (Throwable $e) {
    log::add('myfronius', 'error', '[diagnostic] ' . $e->getMessage());
    http_response_code(500);
    die('Erreur génération diagnostic : ' . htmlspecialchars($e->getMessage(), ENT_QUOTES, 'UTF-8'));
}
