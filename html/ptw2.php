<?php
$ptw_request_started_at = microtime(true);
$ptw_stage_started_at = $ptw_request_started_at;
$ptw_timings = [];
$ptw_cache_stats = ['hits' => 0, 'misses' => 0, 'fetch_ms' => []];
$ptw_mark = function ($stage, $count = null) use (&$ptw_stage_started_at, &$ptw_timings) {
    $now = microtime(true);
    $ptw_timings[$stage] = round(($now - $ptw_stage_started_at) * 1000, 1);
    $ptw_stage_started_at = $now;
    if ($count !== null) $ptw_timings[$stage . '_count'] = $count;
};
require_once 'security.php';

ini_set('session.gc_maxlifetime', 3600 * 24 * 7);
session_set_cookie_params([
    'lifetime' => 3600 * 24 * 7,
    'path' => '/',
    'secure' => true,
    'httponly' => true,
    'samesite' => 'Lax',
]);
$ptw_session_start_started_at = microtime(true);
session_start();
$ptw_timings['session_start_wait_ms'] = round((microtime(true) - $ptw_session_start_started_at) * 1000, 1);

if (empty($_SESSION['ptw_push_csrf']) || !is_string($_SESSION['ptw_push_csrf'])) {
    $_SESSION['ptw_push_csrf'] = bin2hex(random_bytes(32));
}

if (!isset($_SESSION['user_id']) && isset($_COOKIE['discord_access_token'])) {
    $return_path = $_SERVER['REQUEST_URI'] ?? '/';
    if (!is_string($return_path) || $return_path === '' || $return_path[0] !== '/' || substr($return_path, 0, 2) === '//' || strpos($return_path, '\\') !== false || preg_match('/[\\x00-\\x1F\\x7F]/', $return_path)) {
        $return_path = '/';
    }
    header('Location: init-oauth.php?return=' . rawurlencode($return_path));
    exit();
}

require 'guionbotdb.php';
include 'pvariables.php';

$isAdmin = !empty($_SESSION['admin']);
$sessionUserId = $_SESSION['user_id'] ?? null;
$ptwPushCsrf = $_SESSION['ptw_push_csrf'];

if (!isset($_GET['ac'])) {
    header('Location: index.php');
    exit();
}

$allycode = get_required_ally_code();
[$isMyAllycode, $isMyAllycodeConfirmed, $isGuildMate] = set_session_rights_for_allycode($allycode);

// All session values needed by this request have now been copied locally.
// Release the session lock before database, dictionary and rendering work.
session_write_close();

include 'pdata.php';
$ptw_mark('pdata');

if (($_GET['action'] ?? '') === 'push_proposed_teams' && ($_SERVER['REQUEST_METHOD'] ?? '') === 'POST') {
    header('Content-Type: application/x-ndjson; charset=utf-8');
    header('Cache-Control: no-cache, no-store, must-revalidate');
    header('X-Accel-Buffering: no');
    ini_set('output_buffering', 'off');
    ini_set('zlib.output_compression', '0');
    ob_implicit_flush(true);
    while (ob_get_level() > 0) { ob_end_flush(); }
    set_time_limit(300);
    $respond = function ($status, $payload) {
        http_response_code($status);
        echo json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_INVALID_UTF8_SUBSTITUTE);
        exit();
    };
    if (empty($sessionUserId) || !$isMyAllycodeConfirmed) {
        $respond(403, ['err_code' => 403, 'err_txt' => 'This allyCode is not linked and confirmed for your Discord account.']);
    }
    $rawPayload = file_get_contents('php://input');
    if (!is_string($rawPayload) || strlen($rawPayload) > 65536) {
        $respond(400, ['err_code' => 400, 'err_txt' => 'Invalid request payload.']);
    }
    $payload = json_decode($rawPayload, true);
    if (!is_array($payload)) $respond(400, ['err_code' => 400, 'err_txt' => 'Invalid JSON payload.']);
    $csrf = $payload['csrf'] ?? '';
    if (!is_string($csrf) || empty($ptwPushCsrf) || !hash_equals($ptwPushCsrf, $csrf)) {
        $respond(403, ['err_code' => 403, 'err_txt' => 'Invalid security token. Reload the page and try again.']);
    }
    $teams = $payload['teams'] ?? null;
    $validZones = ['B1', 'T1', 'B2', 'T2', 'B3', 'T3', 'B4', 'T4', 'F1', 'F2'];
    if (!is_array($teams) || count($teams) < 1 || count($teams) > 50) {
        $respond(400, ['err_code' => 400, 'err_txt' => 'Select between 1 and 50 proposed teams.']);
    }
    $validatedTeams = [];
    foreach ($teams as $team) {
        if (!is_array($team)) $respond(400, ['err_code' => 400, 'err_txt' => 'Invalid proposed team.']);
        $zone = $team['zone'] ?? '';
        $units = $team['units'] ?? null;
        $datacronId = $team['datacronId'] ?? '';
        if ($datacronId === null) {
            $datacronId = '';
        }
        if (!is_string($zone) || !in_array($zone, $validZones, true) || !is_array($units) || count($units) < 1
            || count($units) > (in_array($zone, ['F1', 'F2'], true) ? 8 : 5)) {
            $respond(400, ['err_code' => 400, 'err_txt' => 'Invalid zone or unit count in proposed team.']);
        }
        // SWGOH datacron IDs are 16-byte URL-safe Base64 values (22 chars, no padding).
        if (!is_string($datacronId) || ($datacronId !== '' && !preg_match('/^[A-Za-z0-9_-]{22}$/', $datacronId))) {
            $respond(400, ['err_code' => 400, 'err_txt' => 'Invalid datacron ID in proposed team.']);
        }
        if (in_array($zone, ['F1', 'F2'], true) && $datacronId !== '') {
            $respond(400, ['err_code' => 400, 'err_txt' => 'Datacrons cannot be deployed with fleet teams.']);
        }
        $seenUnits = [];
        foreach ($units as $unitId) {
            if (!is_string($unitId) || !preg_match('/^[A-Za-z0-9_-]{1,64}$/', $unitId) || isset($seenUnits[$unitId])) {
                $respond(400, ['err_code' => 400, 'err_txt' => 'Invalid or duplicate unit in proposed team.']);
            }
            $seenUnits[$unitId] = true;
        }
        $validatedTeams[] = ['zone' => $zone, 'units' => array_values($units), 'datacronId' => $datacronId];
    }
    $tokenFile = '/home/pi/GuionBot/SERVER_SECRETS/web_commands.token';
    if (!is_readable($tokenFile)) {
        error_log('PTW push teams: web commands token file is unreadable.');
        $respond(503, ['err_code' => 503, 'err_txt' => 'Web commands service is not configured.']);
    }
    $token = trim(file_get_contents($tokenFile));
    if ($token === '') $respond(503, ['err_code' => 503, 'err_txt' => 'Web commands service is not configured.']);
    $requestPayload = json_encode([
        'guild_id' => (string)($player['guild_id'] ?? ''),
        'allyCode' => (string)$allycode,
        'teams' => $validatedTeams,
    ], JSON_UNESCAPED_UNICODE | JSON_INVALID_UTF8_SUBSTITUTE);
    $ch = curl_init('http://127.0.0.1:9000/DeployTWTeams');
    $streamed = false;
    curl_setopt_array($ch, [
        CURLOPT_POST => true, CURLOPT_RETURNTRANSFER => false,
        CURLOPT_HTTPHEADER => ['Content-Type: application/json', 'Authorization: Bearer ' . $token],
        CURLOPT_POSTFIELDS => $requestPayload, CURLOPT_CONNECTTIMEOUT => 2, CURLOPT_TIMEOUT => 300,
        CURLOPT_WRITEFUNCTION => function ($curl, $chunk) use (&$streamed) {
            $streamed = true;
            echo $chunk;
            flush();
            return strlen($chunk);
        },
    ]);
    $curlResult = curl_exec($ch);
    $curlError = curl_error($ch);
    curl_close($ch);
    if ($curlResult === false) {
        error_log('PTW push teams service connection error: ' . $curlError);
        if (!$streamed) {
            echo json_encode(['type' => 'error', 'err_code' => 502, 'err_txt' => 'Web commands service unavailable.']) . "\n";
            flush();
        }
    }

    // This request is an NDJSON streaming endpoint, not a page render.
    // Do not append the normal PTW HTML to the stream after cURL completes.
    exit();
}
include 'portrait.php';
$ptw_mark('portrait_include');

// Find the most recent TW recorded for the player's current guild.
$tw_id = null;
try {
    $stmt = $conn_guionbot->prepare(
        "SELECT id
         FROM tw_history
         WHERE guild_id = :guild_id
         ORDER BY start_date DESC
         LIMIT 1"
    );
    $stmt->execute([':guild_id' => $player['guild_id']]);
    $tw_id = $stmt->fetchColumn();
} catch (PDOException $e) {
    error_log('Error fetching player TW: ' . $e->getMessage());
}

// twvariables.php provides the complete TW information, including scores
// and potential scores, and twheader.php renders the common TW map.
$tw = null;
if ($tw_id !== false && $tw_id !== null) {
    $tw_id = (int) $tw_id;
    include 'twvariables.php';
}
$ptw_mark('twvariables');

// Load all recorded TWs for the player's guild. The current/latest TW is
// intentionally omitted from the import selector and historical team list.
$tw_history_options = [];
$previous_tw_ids = [];
try {
    $history_stmt = $conn_guionbot->prepare(
        "SELECT id, start_date FROM tw_history
         WHERE guild_id = :guild_id
         ORDER BY start_date DESC"
    );
    $history_stmt->execute([':guild_id' => $player['guild_id']]);
    $all_tw_history = $history_stmt->fetchAll(PDO::FETCH_ASSOC);
    $tw_history_options = array_slice($all_tw_history, 1);
    $previous_tw_ids = array_map('intval', array_column($tw_history_options, 'id'));
} catch (PDOException $e) {
    error_log('Error fetching TW history options: ' . $e->getMessage());
}

// Get the player's squads for this TW.
$squad_list = [];
if ($tw) {
    try {
        $stmt = $conn_guionbot->prepare(
            "SELECT
                tw_squad_cells.squad_id,
                tw_squads.player_name,
                tw_squads.zone_name,
                tw_squad_cells.defId,
                tw_squad_cells.cellIndex,
                tw_squad_cells.level,
                tw_squad_cells.tier,
                tw_squad_cells.unitRelicTier,
                tw_squad_cells.zetaCount,
                tw_squad_cells.omicronCount,
                datacrons.id AS datacron_id,
                datacrons.setId AS datacron_setId,
                datacrons.focused AS datacron_focused,
                datacrons.level_3 AS datacron_level_3,
                datacrons.level_6 AS datacron_level_6,
                datacrons.level_9 AS datacron_level_9,
                datacrons.level_12 AS datacron_level_12,
                datacrons.level_15 AS datacron_level_15
             FROM tw_squad_cells
             JOIN tw_squads
                 ON tw_squads.id = tw_squad_cells.squad_id
             LEFT JOIN datacrons
                 ON datacrons.id = tw_squads.datacron_id
             WHERE tw_squads.tw_id = :tw_id
               AND tw_squads.player_name = :player_name
             ORDER BY
                FIELD(
                    tw_squads.zone_name,
                    'B1', 'T1', 'B2', 'T2',
                    'B3', 'T3', 'B4', 'T4',
                    'F1', 'F2'
                ),
                tw_squad_cells.squad_id,
                tw_squad_cells.cellIndex"
        );
        $stmt->execute([
            ':tw_id' => $tw_id,
            ':player_name' => $player['name'],
        ]);
        $squad_list = $stmt->fetchAll(PDO::FETCH_ASSOC);
    } catch (PDOException $e) {
        error_log('Error fetching player TW squads: ' . $e->getMessage());
    }
}

// Group cells into teams, then teams by zone.
$squads_by_zone = [];
foreach ($squad_list as $cell) {
    $squad_id = (string) $cell['squad_id'];

    if (!isset($squads_by_zone[$cell['zone_name']])) {
        $squads_by_zone[$cell['zone_name']] = [];
    }

    if (!isset($squads_by_zone[$cell['zone_name']][$squad_id])) {
        $squads_by_zone[$cell['zone_name']][$squad_id] = [
            'zone_name' => $cell['zone_name'],
            'player_name' => $cell['player_name'],
            'datacron' => !empty($cell['datacron_id']) ? [
                'id' => $cell['datacron_id'],
                'setId' => $cell['datacron_setId'],
                'focused' => $cell['datacron_focused'],
                'level_3' => $cell['datacron_level_3'],
                'level_6' => $cell['datacron_level_6'],
                'level_9' => $cell['datacron_level_9'],
                'level_12' => $cell['datacron_level_12'],
                'level_15' => $cell['datacron_level_15'],
            ] : null,
            'cells' => [],
        ];
    }

    $squads_by_zone[$cell['zone_name']][$squad_id]['cells'][] = $cell;
}

// Keep the same logical order as the TW map.
$zone_order = [
    'B1', 'T1', 'B2', 'T2',
    'B3', 'T3', 'B4', 'T4',
    'F1', 'F2',
];

$ordered_squads_by_zone = [];
foreach ($zone_order as $zone_name) {
    if (isset($squads_by_zone[$zone_name])) {
        $ordered_squads_by_zone[$zone_name] = $squads_by_zone[$zone_name];
    }
}

$tw_zones = $zone_order;

$zone_team_counts = [];
foreach ($tw_zones as $zone_name) {
    $zone_team_counts[$zone_name] = isset($squads_by_zone[$zone_name])
        ? count($squads_by_zone[$zone_name])
        : 0;
}

$dict_units_file = __DIR__ . '/../DATA/unitsList_dict.json';
$dict_load_started_at = microtime(true);
$dict_units = load_cached_json_file($dict_units_file, function ($source) {
    $light = [];
    foreach ($source as $def_id => $unit) {
        $light[$def_id] = [
            'name' => $unit['name'] ?? $def_id,
            'forceAlignment' => $unit['forceAlignment'] ?? 0,
            'combatType' => $unit['combatType'] ?? 1,
            'categoryId' => $unit['categoryId'] ?? [],
        ];
    }
    return $light;
});
$dict_units = is_array($dict_units) ? $dict_units : [];
$ptw_timings['unit_dictionary_cached_load_ms'] = round((microtime(true) - $dict_load_started_at) * 1000, 1);

$dict_capas_file = __DIR__ . '/../DATA/unit_capa_list.json';
$dict_capas_started_at = microtime(true);
$dict_capas = load_cached_json_file($dict_capas_file);
$dict_capas = is_array($dict_capas) ? $dict_capas : [];
$ptw_timings['capa_dictionary_cached_load_ms'] = round((microtime(true) - $dict_capas_started_at) * 1000, 1);

$icons_started_at = microtime(true);
$datacron_icons = load_datacron_icons($conn_guionbot);
$ptw_timings['datacron_icons_ms'] = round((microtime(true) - $icons_started_at) * 1000, 1);

$categories_started_at = microtime(true);
$dict_categories_file = __DIR__ . '/../DATA/categoryList_dict.json';
$dict_categories = load_cached_json_file($dict_categories_file, function ($source) {
    $compact = [];
    foreach ($source as $category_id => $category) {
        if (is_array($category) && isset($category['descKey']) && is_string($category['descKey'])) {
            $compact[$category_id] = ['descKey' => $category['descKey']];
        }
    }
    return $compact;
}, 'ptw-desc-key-v1');
$dict_categories = is_array($dict_categories) ? $dict_categories : [];
$ptw_timings['categories_dictionary_ms'] = round((microtime(true) - $categories_started_at) * 1000, 1);

$ptw_mark('other_dictionaries');

// Historical TW imports are loaded on demand. This endpoint deliberately runs
// before roster and current-datacron processing so it does not repeat that work.
if (($_GET['action'] ?? '') === 'load_tw_history' && ($_SERVER['REQUEST_METHOD'] ?? '') === 'GET') {
    header('Content-Type: application/json; charset=utf-8');
    header('Cache-Control: no-store');
    $respondHistory = function ($status, $payload) {
        http_response_code($status);
        echo json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_INVALID_UTF8_SUBSTITUTE);
        exit();
    };

    if (empty($sessionUserId) || (!$isGuildMate && !$isAdmin)) {
        $respondHistory(403, ['error' => 'You are not allowed to access this Territory War.']);
    }

    $historyTwId = filter_input(INPUT_GET, 'tw_id', FILTER_VALIDATE_INT);
    if (!$historyTwId || $historyTwId < 1) {
        $respondHistory(400, ['error' => 'Invalid Territory War.']);
    }

    $historyLoadStartedAt = microtime(true);
    try {
        $checkHistoryStmt = $conn_guionbot->prepare(
            "SELECT id FROM tw_history WHERE id = :tw_id AND guild_id = :guild_id LIMIT 1"
        );
        $checkHistoryStmt->execute([
            ':tw_id' => $historyTwId,
            ':guild_id' => $player['guild_id'],
        ]);
        if (!$checkHistoryStmt->fetchColumn()) {
            $respondHistory(404, ['error' => 'Territory War not found.']);
        }

        $importStmt = $conn_guionbot->prepare(
            "SELECT tw_squads.id AS squad_id, tw_squads.tw_id, tw_squads.zone_name,
                    tw_squad_cells.defId, tw_squad_cells.cellIndex,
                    tw_squad_cells.level, tw_squad_cells.tier,
                    tw_squad_cells.unitRelicTier, tw_squad_cells.zetaCount,
                    tw_squad_cells.omicronCount,
                    datacrons.id AS datacron_id, datacrons.setId AS datacron_setId,
                    datacrons.focused AS datacron_focused,
                    datacrons.level_3 AS datacron_level_3, datacrons.level_6 AS datacron_level_6,
                    datacrons.level_9 AS datacron_level_9, datacrons.level_12 AS datacron_level_12,
                    datacrons.level_15 AS datacron_level_15
             FROM tw_squads
             JOIN tw_squad_cells ON tw_squad_cells.squad_id = tw_squads.id
             LEFT JOIN datacrons ON datacrons.id = tw_squads.datacron_id
             WHERE tw_squads.tw_id = :tw_id
               AND tw_squads.player_name = :player_name
             ORDER BY FIELD(tw_squads.zone_name, 'B1','T1','B2','T2','B3','T3','B4','T4','F1','F2'),
                      tw_squads.id, tw_squad_cells.cellIndex"
        );
        $importStmt->execute([
            ':tw_id' => $historyTwId,
            ':player_name' => $player['name'],
        ]);
        $importSquadList = $importStmt->fetchAll(PDO::FETCH_ASSOC);
    } catch (PDOException $e) {
        error_log('Error fetching historical TW squads: ' . $e->getMessage());
        $respondHistory(500, ['error' => 'Unable to load historical teams.']);
    }

    $historyDatacrons = [];
    foreach ($importSquadList as $historyCell) {
        if (empty($historyCell['datacron_id'])) continue;
        $historyDatacrons[(string) $historyCell['datacron_id']] = [
            'id' => $historyCell['datacron_id'],
            'setId' => $historyCell['datacron_setId'],
            'level_3' => $historyCell['datacron_level_3'],
            'level_6' => $historyCell['datacron_level_6'],
            'level_9' => $historyCell['datacron_level_9'],
            'level_12' => $historyCell['datacron_level_12'],
            'level_15' => $historyCell['datacron_level_15'],
        ];
    }
    $historyDictionaryStartedAt = microtime(true);
    $historyDictionaries = load_ptw_datacron_dictionaries(array_values($historyDatacrons));
    $dict_abilities = $historyDictionaries['abilities'];
    $FRE_FR = $historyDictionaries['localization'];
    $historyDictionaryMs = round((microtime(true) - $historyDictionaryStartedAt) * 1000, 1);

    $rarityValues = [
        'ONE_STAR' => 1, 'TWO_STAR' => 2, 'THREE_STAR' => 3,
        'FOUR_STAR' => 4, 'FIVE_STAR' => 5, 'SIX_STAR' => 6, 'SEVEN_STAR' => 7,
    ];
    $importTeamsByZone = [];
    foreach ($importSquadList as $cell) {
        $sid = (string) $cell['squad_id'];
        $zone = (string) $cell['zone_name'];
        if (!isset($importTeamsByZone[$zone][$sid])) {
            $importTeamsByZone[$zone][$sid] = [
                'zone' => $zone,
                'units' => [],
                'unitData' => [],
                'datacronId' => (string) ($cell['datacron_id'] ?? ''),
                'datacronHtml' => '',
                'datacron' => !empty($cell['datacron_id']) ? [
                    'id' => $cell['datacron_id'], 'setId' => $cell['datacron_setId'],
                    'focused' => $cell['datacron_focused'], 'level_3' => $cell['datacron_level_3'],
                    'level_6' => $cell['datacron_level_6'], 'level_9' => $cell['datacron_level_9'],
                    'level_12' => $cell['datacron_level_12'], 'level_15' => $cell['datacron_level_15'],
                ] : null,
            ];
        }

        $parts = explode(':', (string) $cell['defId']);
        $shortId = (string) $parts[0];
        $unitInfo = $dict_units[$shortId] ?? [];
        $isShip = (int) ($unitInfo['combatType'] ?? 1) === 2;
        $unitName = $unitInfo['name'] ?? $shortId;
        $portraitName = $unitName;

        ob_start();
        display_portrait(
            $shortId,
            $unitInfo['forceAlignment'] ?? 0,
            $rarityValues[$parts[1] ?? 'SEVEN_STAR'] ?? 7,
            $isShip ? 0 : (int) $cell['tier'],
            (int) $cell['unitRelicTier'],
            (int) $cell['zetaCount'],
            (int) $cell['omicronCount'],
            $isShip,
            $portraitName,
            $isShip && (int) $cell['cellIndex'] >= 4
        );
        $portraitHtml = ob_get_clean();

        $teamRef =& $importTeamsByZone[$zone][$sid];
        $teamRef['units'][] = $shortId;
        if (!empty($cell['datacron_id']) && $teamRef['datacronHtml'] === '') {
            ob_start();
            display_datacron($teamRef['datacron'], $datacron_icons, $dict_categories, $dict_abilities, $FRE_FR, true);
            $teamRef['datacronHtml'] = ob_get_clean();
        }
        $teamRef['unitData'][] = [
            'id' => $shortId,
            'portrait' => $portraitHtml,
            'name' => $unitName,
            'isShip' => $isShip,
        ];
        unset($teamRef);
    }

    // The history endpoint runs before twheader.php initializes $zones.
    // Fetch the current TW's home-zone command messages directly for its headers.
    $importZoneCommands = [];
    try {
        $commandStmt = $conn_guionbot->prepare(
            "SELECT zone_name, commandMsg
             FROM tw_zones
             WHERE tw_id = :tw_id AND side = 'home'"
        );
        $commandStmt->execute([':tw_id' => $tw_id]);
        foreach ($commandStmt->fetchAll(PDO::FETCH_ASSOC) as $zoneCommand) {
            $importZoneCommands[$zoneCommand['zone_name']] = $zoneCommand['commandMsg'] ?? '';
        }
    } catch (PDOException $e) {
        error_log('Error fetching TW zone command messages for history import: ' . $e->getMessage());
    }

    ob_start();
    $twZones = ['B1', 'T1', 'B2', 'T2', 'B3', 'T3', 'B4', 'T4', 'F1', 'F2'];
    $hasTeams = false;
    foreach ($twZones as $importZone) {
        if (empty($importTeamsByZone[$importZone])) continue;
        $hasTeams = true;
        ?>
        <div class="card tw-zone">
            <div class="tw-zone-header">
                <h4><?php echo htmlspecialchars($importZone, ENT_QUOTES, 'UTF-8'); ?></h4>
                <?php if (!empty($importZoneCommands[$importZone])): ?>
                    <span class="tw-zone-command"><?php echo htmlspecialchars($importZoneCommands[$importZone], ENT_QUOTES, 'UTF-8'); ?></span>
                <?php endif; ?>
            </div>
            <?php foreach ($importTeamsByZone[$importZone] as $importTeam): ?>
                <?php
                $teamPayload = json_encode([
                    'zone' => $importTeam['zone'],
                    'units' => $importTeam['units'],
                    'datacronId' => $importTeam['datacronId'],
                    'datacronHtml' => $importTeam['datacronHtml'],
                ], JSON_HEX_TAG | JSON_HEX_AMP | JSON_HEX_APOS | JSON_HEX_QUOT);
                ?>
                <div class="tw-team">
                    <div class="tw-team-slider">
                    <div class="tw-import-team-row">
                        <div class="tw-team-portraits">
                            <?php foreach ($importTeam['unitData'] as $unitIndex => $importUnit): ?>
                                <div data-unit-id="<?php echo htmlspecialchars($importUnit['id'], ENT_QUOTES, 'UTF-8'); ?>"
                                     data-base-title="<?php echo htmlspecialchars($importUnit['name'], ENT_QUOTES, 'UTF-8'); ?>"
                                     <?php echo ($importUnit['isShip'] && $unitIndex >= 4) ? 'class="tw-fleet-reinforcement"' : ''; ?>
                                     title="<?php echo htmlspecialchars($importUnit['name'], ENT_QUOTES, 'UTF-8'); ?>"><?php echo $importUnit['portrait']; ?></div>
                            <?php endforeach; ?>
                            <?php if ($importTeam['datacronId'] !== ''): ?>
                                <div class="tw-import-datacron" data-datacron-id="<?php echo htmlspecialchars($importTeam['datacronId'], ENT_QUOTES, 'UTF-8'); ?>"><?php echo $importTeam['datacronHtml']; ?></div>
                            <?php endif; ?>
                        </div>
                        <div class="tw-import-actions">
                            <button type="button" class="tw-add-team ptw2-create-action ptw2-team-action tw-import-add tw-import-add-selected" data-team="<?php echo htmlspecialchars($teamPayload, ENT_QUOTES, 'UTF-8'); ?>">Add in <span class="tw-import-target-zone">B1</span></button>
                            <button type="button" class="tw-add-team ptw2-create-action ptw2-team-action tw-import-add tw-import-add-previous" data-team="<?php echo htmlspecialchars($teamPayload, ENT_QUOTES, 'UTF-8'); ?>">Add in <?php echo htmlspecialchars($importZone, ENT_QUOTES, 'UTF-8'); ?></button>
                            <button type="button" class="tw-add-team ptw2-create-action ptw2-team-action tw-import-edit" data-team="<?php echo htmlspecialchars($teamPayload, ENT_QUOTES, 'UTF-8'); ?>">Edit</button>
                        </div>
                    </div>
                    </div>
                </div>
            <?php endforeach; ?>
        </div>
        <?php
    }
    if (!$hasTeams) {
        echo '<p>No teams found for this player in this Territory War.</p>';
    }
    $historyHtml = ob_get_clean();
    error_log('PTW_HISTORY_LOAD_TIMING ' . json_encode([
        'tw_id' => $historyTwId,
        'squad_cells' => count($importSquadList),
        'teams' => array_sum(array_map('count', $importTeamsByZone)),
        'elapsed_ms' => round((microtime(true) - $historyLoadStartedAt) * 1000, 1),
        'html_bytes' => strlen($historyHtml),
        'dictionary_ms' => $historyDictionaryMs,
        'ability_dictionary_ms' => $historyDictionaries['ability_load_ms'],
        'localization_dictionary_ms' => $historyDictionaries['localization_load_ms'],
        'ability_count' => $historyDictionaries['ability_count'],
        'localization_count' => $historyDictionaries['localization_count'],
        'peak_memory_mb' => round(memory_get_peak_usage(true) / 1048576, 1),
    ], JSON_UNESCAPED_SLASHES));
    $respondHistory(200, ['html' => $historyHtml, 'teamCount' => array_sum(array_map('count', $importTeamsByZone))]);
}

$used_unit_ids = [];
foreach ($squad_list as $cell) {
    $def_parts = explode(':', (string) $cell['defId']);
    $used_unit_ids[(string) $def_parts[0]] = true;
}

$roster_units = [];
try {
    $query_started_at = microtime(true);
    $stmt = $conn_guionbot->prepare(
        "SELECT
            r.defId,
            r.combatType,
            r.forceAlignment,
            r.gear,
            r.level,
            r.rarity,
            r.relic_currentTier,
            GROUP_CONCAT(
                CONCAT(rs.name, ':', rs.level)
                SEPARATOR ','
            ) AS skill_levels,
            COALESCE(
                SUM(
                    CASE
                        WHEN rs.omicron_type = 'TW' AND rs.level > 0 THEN 1
                        ELSE 0
                    END
                ),
                0
            ) AS omicron_count
         FROM roster r
         LEFT JOIN roster_skills rs ON rs.roster_id = r.id
         WHERE r.allyCode = :allycode
           AND ISNULL(r.eraLevel)
         GROUP BY
            r.id,
            r.defId,
            r.combatType,
            r.forceAlignment,
            r.gear,
            r.level,
            r.rarity,
            r.relic_currentTier
         ORDER BY r.combatType, r.gp DESC"
    );
    $stmt->execute([':allycode' => $allycode]);
    $roster_rows = $stmt->fetchAll(PDO::FETCH_ASSOC);
    $roster_processing_started_at = microtime(true);
    $ptw_timings['roster_sql_ms'] = round(($roster_processing_started_at - $query_started_at) * 1000, 1);
    $ptw_timings['roster_rows'] = count($roster_rows);

    $roster_zeta_ms = 0.0;
    $roster_portrait_ms = 0.0;
    $roster_metadata_ms = 0.0;
    $roster_unit_build_ms = 0.0;
    $roster_zeta_count = 0;
    $roster_portrait_count = 0;
    $roster_metadata_count = 0;
    $roster_skipped_count = 0;

    foreach ($roster_rows as $roster_unit) {
        $def_id = (string) $roster_unit['defId'];

        if (!isset($dict_units[$def_id]) || isset($used_unit_ids[$def_id])) {
            $roster_skipped_count++;
            continue;
        }

        $zeta_count = 0;
        $zeta_started_at = microtime(true);
        if (isset($dict_capas[$def_id]) && !empty($roster_unit['skill_levels'])) {
            foreach (explode(',', $roster_unit['skill_levels']) as $skill_data) {
                [$skill_name, $skill_level] = array_pad(explode(':', $skill_data, 2), 2, null);
                if (
                    $skill_name !== null
                    && $skill_level !== null
                    && isset($dict_capas[$def_id][$skill_name]['zetaTier'])
                    && (int) $dict_capas[$def_id][$skill_name]['zetaTier'] < 99
                    && (int) $skill_level >= (int) $dict_capas[$def_id][$skill_name]['zetaTier']
                ) {
                    $zeta_count++;
                } else if ($skill_name == 'GL')
                {
                    $zeta_count++;
                }
            }
        }

        $roster_zeta_ms += microtime(true) - $zeta_started_at;
        $roster_zeta_count++;

        // unit selector
        $portrait_started_at = microtime(true);
        ob_start();
        display_portrait(
            $def_id,
            (int) $roster_unit['forceAlignment'],
            max(1, min(7, (int) $roster_unit['rarity'])),
            (int) $roster_unit['gear'],
            (int) $roster_unit['relic_currentTier'],
            $zeta_count,
            (int) $roster_unit['omicron_count'],
            (int) $roster_unit['combatType'] === 2,
            $dict_units[$def_id]['name'] ?? $def_id
        );
        $portrait_html = ob_get_clean();
        $roster_portrait_ms += microtime(true) - $portrait_started_at;
        $roster_portrait_count++;

        $metadata_started_at = microtime(true);
        $search_metadata = [];
        foreach (($dict_units[$def_id]['categoryId'] ?? []) as $category_id) {
            if (
                isset($dict_categories[$category_id]['descKey'])
                && is_string($dict_categories[$category_id]['descKey'])
                && $dict_categories[$category_id]['descKey'] !== ''
            ) {
                $search_metadata[] = $dict_categories[$category_id]['descKey'];
            }
        }
        $search_metadata = array_values(array_unique($search_metadata));
        $roster_metadata_ms += microtime(true) - $metadata_started_at;
        $roster_metadata_count++;

        $unit_build_started_at = microtime(true);
        $roster_units[] = [
            'id' => $def_id,
            'name' => $dict_units[$def_id]['name'] ?? $def_id,
            'searchMetadata' => $search_metadata,
            'isShip' => (int) $roster_unit['combatType'] === 2,
            'isCapital' => strpos($def_id, 'CAPITAL') === 0,
            'portrait' => $portrait_html,
        ];
        $roster_unit_build_ms += microtime(true) - $unit_build_started_at;
    }

    $ptw_timings['roster_zeta_ms'] = round($roster_zeta_ms * 1000, 1);
    $ptw_timings['roster_zeta_count'] = $roster_zeta_count;
    $ptw_timings['roster_portrait_ms'] = round($roster_portrait_ms * 1000, 1);
    $ptw_timings['roster_portrait_count'] = $roster_portrait_count;
    $ptw_timings['roster_metadata_ms'] = round($roster_metadata_ms * 1000, 1);
    $ptw_timings['roster_metadata_count'] = $roster_metadata_count;
    $ptw_timings['roster_unit_build_ms'] = round($roster_unit_build_ms * 1000, 1);
    $ptw_timings['roster_skipped_count'] = $roster_skipped_count;
} catch (PDOException $e) {
    error_log('Error fetching player roster for TW team creator: ' . $e->getMessage());
}
$ptw_mark('roster_processing', count($roster_units));

$player_datacrons = [];
if ($tw) {
    try {
        $stmt = $conn_guionbot->prepare(
            "SELECT id, setId, focused, level_3, level_6, level_9, level_12, level_15
             FROM datacrons
             WHERE allyCode = :allycode
               AND id NOT IN (
                   SELECT datacron_id
                   FROM tw_squads
                   WHERE tw_id = :tw_id
                     AND player_name = :player_name
                     AND datacron_id IS NOT NULL
               )
             ORDER BY 
                setId,
                CASE
                WHEN NOT isnull(level_15) THEN 15
                WHEN NOT isnull(level_12) THEN 12
                WHEN NOT isnull(level_9) THEN 9
                WHEN NOT isnull(level_6) THEN 6
                WHEN NOT isnull(level_3) THEN 3
                ELSE 0 END DESC;
            "
        );
        $stmt->execute([
            ':allycode' => $allycode,
            ':tw_id' => $tw_id,
            ':player_name' => $player['name'],
        ]);
        $player_datacrons = $stmt->fetchAll(PDO::FETCH_ASSOC);

        // Keep the complete inventory separately: the selector above excludes
        // datacrons already deployed in this TW, but historical imports must
        // distinguish those from datacrons the player no longer owns.
        $inventory_stmt = $conn_guionbot->prepare(
            "SELECT id FROM datacrons WHERE allyCode = :allycode"
        );
        $inventory_stmt->execute([':allycode' => $allycode]);
        $player_datacron_ids = array_map('strval', $inventory_stmt->fetchAll(PDO::FETCH_COLUMN));
    } catch (PDOException $e) {
        error_log('Error fetching player datacrons: ' . $e->getMessage());
        $player_datacron_ids = [];
    }
} else {
    $player_datacron_ids = [];
}

$currentDatacrons = [];
foreach ($squad_list as $currentCell) {
    if (empty($currentCell['datacron_id'])) continue;
    $currentDatacrons[(string) $currentCell['datacron_id']] = [
        'id' => $currentCell['datacron_id'],
        'setId' => $currentCell['datacron_setId'],
        'level_3' => $currentCell['datacron_level_3'],
        'level_6' => $currentCell['datacron_level_6'],
        'level_9' => $currentCell['datacron_level_9'],
        'level_12' => $currentCell['datacron_level_12'],
        'level_15' => $currentCell['datacron_level_15'],
    ];
}
foreach ($player_datacrons as $currentDatacron) {
    if (!empty($currentDatacron['id'])) {
        $currentDatacrons[(string) $currentDatacron['id']] = $currentDatacron;
    }
}
$dictionaryStartedAt = microtime(true);
$ptwDictionaries = load_ptw_datacron_dictionaries(array_values($currentDatacrons));
$dict_abilities = $ptwDictionaries['abilities'];
$FRE_FR = $ptwDictionaries['localization'];
$ptw_timings['ability_dictionary_cached_load_ms'] = $ptwDictionaries['ability_load_ms'];
$ptw_timings['localization_dictionary_ms'] = $ptwDictionaries['localization_load_ms'];
$ptw_timings['datacron_dictionary_total_ms'] = round((microtime(true) - $dictionaryStartedAt) * 1000, 1);
$ptw_timings['datacron_ability_count'] = $ptwDictionaries['ability_count'];
$ptw_timings['datacron_localization_count'] = $ptwDictionaries['localization_count'];

$ptw_mark('datacron_queries', count($player_datacrons));
$player_datacron_html = [];
foreach ($player_datacrons as $datacron) {
    ob_start();
    display_datacron($datacron, $datacron_icons, $dict_categories, $dict_abilities, $FRE_FR, true);
    $player_datacron_html[(string) $datacron['id']] = ob_get_clean();
}

$ptw_mark('datacron_rendering', count($player_datacron_html));

$rarity_values = [
    'ONE_STAR' => 1,
    'TWO_STAR' => 2,
    'THREE_STAR' => 3,
    'FOUR_STAR' => 4,
    'FIVE_STAR' => 5,
    'SIX_STAR' => 6,
    'SEVEN_STAR' => 7,
];

$ptw_mark('historical_teams_deferred', 0);
$ptw_timings['total_php_before_html_ms'] = round((microtime(true) - $ptw_request_started_at) * 1000, 1);
$ptw_timings['peak_memory_mb'] = round(memory_get_peak_usage(true) / 1048576, 1);
$ptw_timings['response_content_length_before_html'] = 0;
$ptw_timings['dictionary_cache_hits'] = $ptw_cache_stats['hits'];
$ptw_timings['dictionary_cache_misses'] = $ptw_cache_stats['misses'];
$ptw_timings['dictionary_cache_fetch_ms'] = $ptw_cache_stats['fetch_ms'];
error_log('PTW_LOAD_TIMING ' . json_encode($ptw_timings, JSON_UNESCAPED_SLASHES));
?>
<!DOCTYPE html>
<html>
<head>
    <title>GuiOn bot for SWGOH</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <link rel="stylesheet" href="basic.css">
    <link rel="stylesheet" href="tables.css">
    <link rel="stylesheet" href="navbar.css">
    <link rel="stylesheet" href="main.1.008.css">
    <link rel="stylesheet" href="portrait.css">
    <link rel="stylesheet" href="https://fonts.googleapis.com/icon?family=Material+Icons">
    <style>
        .tw-tabs { display: flex; gap: 0.5rem; margin: 1.25rem 0 0; flex-wrap: wrap; }
        .tw-tab { padding: 0.65rem 1rem; border: 1px solid #bbb; border-bottom: 0; border-radius: 5px 5px 0 0; cursor: pointer; background: #eee; color: inherit; }
        .tw-tab.active { background: #fff; font-weight: bold; border-color: #888; }
        .tw-tab-panel { border-top: 1px solid #888; padding-top: 1rem; }
        .tw-import-add { margin: 0; }
        .tw-import-actions { display: flex; flex-direction: column; align-items: stretch; gap: 0.35rem; flex: 0 0 auto; }
        .tw-import-team-row {
            display: flex;
            align-items: flex-start;
            gap: 0.5rem;
            width: max-content;
            min-width: 100%;
            box-sizing: border-box;
        }
        .tw-import-team-row .tw-team-portraits {
            flex: 0 0 auto;
            width: max-content;
            min-width: max-content;
        }
        .tw-import-actions {
            position: relative;
            z-index: 2;
        }
        .tw-shared-zone-controls { display: flex; flex-direction: column; align-items: flex-start; gap: 0.35rem; margin: 1rem 0 0.5rem; }
        .tw-inline-select { display: inline-flex; align-items: center; gap: 0.5rem; }
        .tw-inline-select label { margin: 0; white-space: nowrap; }
        .tw-inline-select select { width: auto; max-width: 100%; }
        .tw-zone-teams {
            display: grid;
            grid-template-columns: minmax(0, 1fr);
            gap: 1.25rem;
            min-width: 0;
            width: 100%;
        }

        .tw-zone {
            width: 100%;
            min-width: 0;
            max-width: 100%;
            box-sizing: border-box;
            overflow-x: auto;
            overflow-y: hidden;
            -webkit-overflow-scrolling: touch;
            overscroll-behavior-x: contain;
            scrollbar-width: thin;
        }

        /* Each team owns its horizontal scroll area. Constrain the wrapper,
           not the portraits, so mobile layouts never widen the page/card. */
        .tw-team-slider {
            display: block;
            position: relative;
            width: 100%;
            min-width: 0;
            max-width: 100%;
            box-sizing: border-box;
            overflow-x: auto !important;
            overflow-y: hidden;
            -webkit-overflow-scrolling: touch;
            overscroll-behavior-x: contain;
            touch-action: pan-x pan-y;
            scrollbar-width: thin;
        }

        /* Give the scrollport a genuinely wider child. Without an explicit
           max-content width, flex/grid sizing can make the row fit the card
           and leave nothing for the browser to scroll. */
        .tw-team-slider > .tw-team-portraits,
        .tw-team-slider > .tw-import-team-row,
        .tw-team-slider > .tw-selected-team {
            display: flex;
            width: max-content !important;
            min-width: max-content;
            max-width: none !important;
        }

        .tw-team-slider > .tw-import-team-row > .tw-team-portraits {
            width: max-content !important;
            min-width: max-content;
            flex: 0 0 auto;
        }

        /* Keep the scrollports within their respective cards on narrow screens. */
        #tw-import-teams,
        #tw-import-tab,
        #tw-create-tab,
        #create-team,
        #tw-team-form,
        .tw-unit-picker {
            min-width: 0;
            max-width: 100%;
            box-sizing: border-box;
        }

        .tw-team {
            width: 100%;
            min-width: 0;
            max-width: 100%;
            box-sizing: border-box;
        }

        .tw-unit-picker,
        .tw-unit-picker > div {
            width: 100%;
            min-width: 0;
            max-width: 100%;
            box-sizing: border-box;
        }

        .tw-zone-header {
            display: flex;
            align-items: baseline;
            gap: 1rem;
            margin-bottom: 0.75rem;
        }

        .tw-zone-header h4 {
            margin: 0;
        }

        .tw-zone-command {
            font-size: 0.95rem;
            font-weight: normal;
        }

        .tw-team {
            margin-bottom: 1rem;
        }

        .tw-team:last-child {
            margin-bottom: 0;
        }

        .tw-team.proposed {
            background: #fff1d6;
            border: 2px solid #f28c28;
            border-radius: 6px;
            padding: 0.5rem;
            width: max-content;
            min-width: 100%;
            box-sizing: border-box;
        }

        .tw-team-proposed-header {
            display: flex;
            align-items: center;
            gap: 1rem;
            margin-bottom: 0.5rem;
            color: #b35a00;
            font-weight: bold;
        }
        .tw-proposed-team-row { display: flex; align-items: flex-start; gap: 0.75rem; width: max-content; min-width: 100%; }
        .tw-proposed-team-row .tw-team-portraits { flex: 0 0 auto; min-width: max-content; }
        .tw-team-actions { display: flex; flex-direction: column; align-items: stretch; gap: 0.35rem; flex: 0 0 auto; }
        .tw-team-edit { border: 0; border-radius: 4px; cursor: pointer; padding: 0.25rem 0.6rem; }
        .tw-import-unit-unavailable { position: relative; opacity: 0.7; }
        .tw-import-unit-unavailable::after {
            content: "";
            position: absolute;
            left: -12%;
            top: 50%;
            width: 124%;
            border-top: 4px solid #d00000;
            transform: rotate(-35deg);
            transform-origin: center;
            pointer-events: none;
            z-index: 10;
        }
        .tw-import-datacron {
            position: relative;
            display: inline-block;
        }
        .tw-import-datacron-unavailable::after {
            content: "";
            position: absolute;
            left: -12%;
            top: 50%;
            width: 124%;
            border-top: 4px solid #d00000;
            transform: rotate(-35deg);
            transform-origin: center;
            pointer-events: none;
            z-index: 10;
        }
        .tw-import-add:disabled { cursor: not-allowed; opacity: 0.45; }

        .tw-team-delete,
        .tw-add-team {
            border: 0;
            border-radius: 4px;
            cursor: pointer;
            padding: 0.25rem 0.6rem;
        }

        .tw-add-team {
            align-self: flex-start;
            margin-left: 0.5rem;
        }

        .tw-push-proposed {
            margin-top: 1rem;
            display: none;
        }

        .tw-team-portraits {
            display: flex;
            align-items: flex-start;
            gap: 2rem;
            min-height: 120px;
            white-space: nowrap;
        }

        .tw-team-portraits > div {
            flex: 0 0 auto;
        }

        .tw-selected-unit.tw-fleet-reinforcement,
        .tw-team-portraits .tw-fleet-reinforcement {
            transform: scale(0.75);
            transform-origin: top left;
            margin-right: -1.5rem;
        }

        .tw-team-creator {
            display: grid;
            gap: 1rem;
        }

        .tw-selected-units {
            display: flex;
            align-items: flex-start;
            flex-wrap: nowrap;
            gap: 0.25rem;
            min-height: 100px;
            width: max-content;
            min-width: 120px;
            box-sizing: border-box;
            padding: 0.75rem;
            border: 1px solid #ccc;
            border-radius: 4px;
        }

        .tw-portrait-slot {
            width: 120px;
            height: 100px;
            display: flex;
            justify-content: center;
            align-items: flex-start;
            flex: 0 0 120px;
        }

        .tw-portrait-slot > .portrait-container {
            flex: 0 0 80px;
        }

        .tw-selected-unit {
            position: relative;
            width: 120px;
            height: 100px;
            flex: 0 0 120px;
        }

        .tw-selected-unit[draggable="true"] {
            cursor: grab;
        }

        .tw-selected-unit.tw-dragging {
            opacity: 0.45;
            cursor: grabbing;
        }

        .tw-selected-unit[draggable="false"] {
            cursor: default;
        }

        .tw-selected-team {
            display: flex;
            align-items: flex-start;
            flex-wrap: nowrap;
            width: max-content;
            min-width: 100%;
            max-width: 100%;
            box-sizing: border-box;
        }

        /* On narrow screens, let the edit area grow to the full team width
           and scroll horizontally instead of squeezing the unit slots. */
        @media (max-width: 768px) {
            .tw-selected-team {
                width: max-content;
                min-width: 100%;
                max-width: none;
            }

            .tw-selected-units {
                flex: 0 0 auto;
            }
        }

        .tw-selected-datacron {
            flex: 0 0 95px;
            width: 95px;
            height: 95px;
            position: relative;
            margin-left: 0.5rem;
        }

        .tw-selected-datacron .datacron-display {
            width: 95px;
            height: 95px;
        }

        .tw-selected-datacron-item {
            position: relative;
            width: 95px;
            height: 95px;
        }

        .tw-selected-datacron-item > button {
            position: absolute;
            top: -0.4rem;
            right: -0.4rem;
            border: 0;
            border-radius: 50%;
            width: 22px;
            height: 22px;
            cursor: pointer;
            z-index: 10;
        }

        .tw-selected-unit button {
            position: absolute;
            top: -0.4rem;
            right: -0.4rem;
            border: 0;
            border-radius: 50%;
            width: 22px;
            height: 22px;
            cursor: pointer;
        }

        .tw-unit-search {
            width: 100%;
            max-width: 420px;
            box-sizing: border-box;
            padding: 0.6rem;
        }

        .tw-unit-results {
            display: flex;
            flex-wrap: wrap;
            gap: 0.5rem;
            max-height: 300px;
            overflow-y: auto;
            padding: 0.5rem;
            border: 1px solid #ccc;
            border-radius: 4px;
        }

        .tw-unit-result {
            cursor: pointer;
            border: 1px solid #ccc;
            background: #fff;
            border-radius: 4px;
            padding: 0;
            width: 120px;
            height: 150px;
            box-sizing: border-box;
            position: relative;
            overflow: visible;
            text-align: center;
        }

        /* The portrait component owns its badge alignment. Keep the selector neutral. */
        .tw-unit-result .tw-portrait-slot {
            justify-content: center;
        }

        .tw-unit-result .tw-portrait-slot > .portrait-container {
            transform: translateX(-11%);
        }

        .tw-datacron-list {
            display: flex;
            flex-wrap: wrap;
            gap: 0.75rem;
            max-height: 260px;
            overflow-y: auto;
            padding: 0.5rem;
            border: 1px solid #ccc;
            border-radius: 4px;
        }

        .tw-datacron-card {
            cursor: pointer;
            width: 95px;
            height: 95px;
            flex: 0 0 95px;
            border: 2px solid transparent;
            border-radius: 6px;
            background: none;
            padding: 0;
            text-align: center;
        }

        .tw-datacron-card .datacron-display {
            width: 95px;
            height: 95px;
        }

        .tw-datacron-card.selected {
            border-color: #333;
        }

        .tw-datacron-card.tw-datacron-new-set {
            margin-left: 1.5rem;
        }

        .tw-datacron-card span {
            display: block;
            font-size: 0.75rem;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }

        .tw-zone-command-creator {
            padding: 0.75rem;
            border-left: 4px solid #888;
            background: #f5f5f5;
        }

        .tw-creator-error {
            color: #b00020;
            font-weight: bold;
        }
        .tw-datacron-touch-tooltip {
            position: fixed;
            z-index: 20000;
            display: none;
            max-width: min(90vw, 420px);
            max-height: 45vh;
            overflow-y: auto;
            padding: 0.7rem 0.85rem;
            border-radius: 6px;
            background: rgba(25, 25, 25, 0.96);
            color: #fff;
            box-shadow: 0 3px 14px rgba(0, 0, 0, 0.4);
            font-size: 0.9rem;
            line-height: 1.35;
            white-space: pre-line;
            pointer-events: none;
        }

        .datacron-display img.datacron-background {
            -webkit-touch-callout: none;
            -webkit-user-select: none;
            user-select: none;
        }

    </style>
<style>
.tw-push-modal{display:none;position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,.72);align-items:center;justify-content:center;padding:20px}
.tw-push-modal.visible{display:flex}
.tw-push-modal-content{width:min(440px,100%);background:var(--bs-body-bg,#fff);color:var(--bs-body-color,#222);border-radius:12px;padding:26px;box-shadow:0 12px 40px rgba(0,0,0,.35);text-align:center}
.tw-push-progress-track{height:18px;background:#dedede;border-radius:10px;overflow:hidden;margin:18px 0 10px}
.tw-push-progress-bar{height:100%;width:0;background:#28a745;transition:width .35s ease}
</style>

<style>
/* PTW2: a separate planning workspace; existing team/roster logic is reused. */
.ptw2-workspace{--ptw2-accent:#5578d8;--ptw2-border:rgba(127,140,160,.25);max-width:1320px;margin:1.2rem auto 3rem}
.ptw2-intro{display:flex;align-items:center;justify-content:space-between;gap:1.5rem;padding:1.35rem 1.55rem;margin-bottom:1.2rem;border:1px solid var(--ptw2-border);border-radius:16px;background:linear-gradient(120deg,rgba(86,120,216,.13),rgba(127,140,160,.04))}
.ptw2-eyebrow{font-size:.7rem;letter-spacing:.13em;font-weight:800;opacity:.68;margin-bottom:.35rem}
.ptw2-intro h2{font-size:1.55rem;margin:.1rem 0 .3rem}
.ptw2-intro p,.ptw2-section-heading p,.ptw2-panel-heading p{margin:0;opacity:.72}
.ptw2-intro-status{display:flex;align-items:center;gap:.55rem;white-space:nowrap;font-size:.82rem;font-weight:650;padding:.55rem .8rem;border:1px solid var(--ptw2-border);border-radius:999px;background:var(--bs-body-bg,rgba(255,255,255,.5))}
.ptw2-status-dot{width:8px;height:8px;border-radius:50%;background:#2eae76;box-shadow:0 0 0 4px rgba(46,174,118,.13)}
.ptw2-section{margin:1rem 0 1.35rem;padding:1.25rem;border:1px solid var(--ptw2-border);border-radius:16px;background:var(--bs-body-bg,rgba(255,255,255,.35));box-shadow:0 5px 22px rgba(0,0,0,.035)}
.ptw2-section-heading{display:flex;align-items:center;justify-content:space-between;gap:1rem;margin-bottom:1rem}
.ptw2-section-heading>div{position:relative;padding-left:2.6rem}
.ptw2-section-heading h3{margin:0 0 .2rem;font-size:1.15rem}
.ptw2-step{position:absolute;left:0;top:.05rem;display:grid;place-items:center;width:1.9rem;height:1.9rem;border-radius:9px;background:rgba(85,120,216,.14);color:var(--ptw2-accent);font-size:.76rem;font-weight:800}
.ptw2-push{display:none;align-items:center;gap:.45rem;margin:0;padding:.7rem 1rem;border-radius:10px;font-weight:750}
.ptw2-push span{font-size:1.15rem}
.ptw2-zone-toolbar{display:grid;grid-template-columns:minmax(180px,260px) 1fr;gap:1rem;padding:1rem;margin-bottom:1rem;border:1px solid var(--ptw2-border);border-radius:12px;background:rgba(127,140,160,.055)}
.ptw2-zone-picker label,.ptw2-zone-command>span{display:block;font-size:.75rem;font-weight:750;opacity:.72;margin-bottom:.35rem}
.ptw2-zone-picker select{width:100%;min-height:42px}
.ptw2-zone-command{align-self:center;min-width:0}
.ptw2-zone-command .tw-zone-command-creator{min-height:1.5rem;font-weight:600}
.ptw2-subheading{display:flex;align-items:center;justify-content:space-between;gap:.75rem;margin:.1rem 0 .7rem}
.ptw2-subheading h4{margin:0;font-size:.95rem}
.ptw2-subheading span{font-size:.72rem;opacity:.62}
.ptw2-current-teams .tw-zone-teams{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr));gap:.75rem}
.ptw2-current-teams .tw-zone{margin:0;min-width:0;overflow:visible}
.ptw2-current-teams .tw-team{margin:.45rem 0}
.ptw2-builder-layout{display:grid;grid-template-columns:245px minmax(0,1fr);gap:1rem;align-items:start}
.ptw2-workflow-nav{display:flex;flex-direction:column;gap:.5rem;position:sticky;top:1rem}
.ptw2-workflow-nav .tw-tab{display:grid;grid-template-columns:35px minmax(0,1fr) 12px;align-items:center;gap:.65rem;width:100%;padding:.85rem .75rem;text-align:left;border:1px solid var(--ptw2-border);border-radius:11px;background:transparent;color:inherit;cursor:pointer}
.ptw2-workflow-nav .tw-tab.active{border-color:rgba(85,120,216,.65);background:rgba(85,120,216,.11);box-shadow:inset 3px 0 var(--ptw2-accent)}
.ptw2-nav-icon{display:grid;place-items:center;width:32px;height:32px;border-radius:9px;background:rgba(127,140,160,.12);font-size:1.15rem}
.ptw2-workflow-nav .tw-tab.active .ptw2-nav-icon{background:rgba(85,120,216,.18);color:var(--ptw2-accent)}
.ptw2-workflow-nav .tw-tab b,.ptw2-workflow-nav .tw-tab small{display:block}
.ptw2-workflow-nav .tw-tab b{font-size:.87rem}
.ptw2-workflow-nav .tw-tab small{font-size:.7rem;opacity:.65;margin-top:.15rem}
.ptw2-nav-chevron{font-size:1.2rem;opacity:.55}
.ptw2-workflow-note{margin-top:.35rem;padding:.85rem;border-radius:10px;background:rgba(127,140,160,.07);font-size:.78rem}
.ptw2-workflow-note p{margin:.3rem 0 0;opacity:.7;line-height:1.4}
.ptw2-builder-content{min-width:0}
.ptw2-panel{min-width:0}
.ptw2-panel-heading{margin:.15rem 0 .85rem}
.ptw2-panel-heading h4{font-size:1.05rem;margin:0 0 .25rem}
.ptw2-panel-heading p{font-size:.82rem}
.ptw2-panel .tw-team-creator{margin:0}
.ptw2-panel .tw-unit-picker{gap:1.2rem}
.ptw2-panel .tw-unit-search{width:100%;box-sizing:border-box}
.ptw2-panel #tw-datacron-selector{margin-top:1.1rem;padding-top:1rem;border-top:1px solid var(--ptw2-border)}
.ptw2-panel #tw-datacron-set{max-width:220px}
.ptw2-creator-hint{margin-top:.8rem;padding:.65rem .8rem;border-radius:8px;background:rgba(127,140,160,.07);font-size:.78rem}
.ptw2-import-card{padding:1rem}
.ptw2-import-card .tw-inline-select{display:flex;align-items:center;gap:.75rem;flex-wrap:wrap;margin-bottom:1rem}
.ptw2-import-card .tw-inline-select label{margin:0}
.ptw2-import-card #tw-history-select{min-width:180px}
.ptw2-workspace .tw-tab-panel[hidden]{display:none!important}
@media(max-width:760px){.ptw2-intro{align-items:flex-start;flex-direction:column;padding:1.1rem}.ptw2-intro h2{font-size:1.3rem}.ptw2-section{padding:.85rem}.ptw2-section-heading{align-items:flex-start;flex-direction:column}.ptw2-zone-toolbar{grid-template-columns:1fr}.ptw2-builder-layout{grid-template-columns:1fr}.ptw2-workflow-nav{position:static;display:grid;grid-template-columns:1fr 1fr}.ptw2-workflow-nav .tw-tab{grid-template-columns:28px minmax(0,1fr);padding:.65rem}.ptw2-nav-icon{width:27px;height:27px}.ptw2-nav-chevron{display:none}.ptw2-workflow-note{grid-column:1/-1}.ptw2-current-teams .tw-zone-teams{grid-template-columns:1fr}}
@media(max-width:420px){.ptw2-workflow-nav{grid-template-columns:1fr}.ptw2-workflow-note{grid-column:auto}.ptw2-workflow-nav .tw-tab{grid-template-columns:32px minmax(0,1fr) 12px}.ptw2-nav-chevron{display:block}}

/* Team builder refresh: persistent composition, focused roster and datacron pickers. */
.ptw2-team-builder{padding:1rem!important}
.ptw2-composition-layout{display:grid;grid-template-columns:minmax(230px,285px) minmax(0,1fr);gap:1.15rem;align-items:start}
.ptw2-composition-panel{position:sticky;top:1rem;min-width:0;padding:1rem;border:1px solid var(--ptw2-border);border-radius:13px;background:rgba(85,120,216,.055)}
.ptw2-composition-heading,.ptw2-picker-heading{display:flex;align-items:center;justify-content:space-between;gap:.75rem;margin-bottom:.75rem}
.ptw2-composition-heading>div,.ptw2-picker-heading>div{display:flex;flex-direction:column;gap:.2rem}
.ptw2-composition-heading b,.ptw2-picker-heading b{font-size:.92rem}
.ptw2-composition-heading span,.ptw2-picker-heading span{font-size:.72rem;opacity:.68}
.ptw2-live-indicator{font-size:.58rem!important;letter-spacing:.08em;font-weight:800;color:#27865b;white-space:nowrap}
.ptw2-composition-panel .tw-team-slider{overflow-x:auto!important;padding-bottom:.25rem}
.ptw2-composition-panel .tw-selected-team{display:flex;flex-direction:column;align-items:stretch;width:100%;min-width:0;max-width:none;gap:.5rem}
.ptw2-composition-panel .tw-selected-units{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));width:100%;min-width:0;gap:.45rem;padding:.5rem;border:1px dashed var(--ptw2-border);background:rgba(127,140,160,.06)}
.ptw2-composition-panel .tw-portrait-slot{width:100%;height:90px;min-width:0;flex:initial}
.ptw2-composition-panel .tw-selected-unit{width:100%;height:90px;min-width:0;flex:initial}
.ptw2-composition-panel .tw-selected-unit .portrait-container{transform:scale(.88);transform-origin:top center}
.ptw2-composition-panel .tw-selected-unit.tw-fleet-reinforcement{transform:none;margin:0}
.ptw2-composition-panel .tw-selected-datacron{width:100%;height:auto;min-height:0;flex:initial;margin:0;display:flex;justify-content:center}
.ptw2-composition-panel .tw-selected-datacron-item{width:95px;height:95px}
.ptw2-composition-panel .ptw2-creator-hint{margin:.65rem 0;font-size:.73rem;line-height:1.4}
.ptw2-create-action{display:block;width:100%;margin:.65rem 0 0!important;padding:.7rem 1rem!important;border-radius:9px!important;font-weight:750}
.ptw2-create-action:disabled{opacity:.42;cursor:not-allowed}
.ptw2-selection-workspace{min-width:0;display:grid;gap:1rem}
.ptw2-unit-section,.ptw2-datacron-section{min-width:0;padding:1rem;border:1px solid var(--ptw2-border);border-radius:13px}
.ptw2-picker-heading{margin-bottom:.65rem}
.ptw2-result-count{white-space:nowrap}
.ptw2-search-wrap{display:block;margin-bottom:.65rem}
.ptw2-search-wrap input{width:100%;max-width:none;margin:0;padding:.7rem .8rem;border:1px solid var(--ptw2-border);border-radius:9px;background:var(--bs-body-bg,white);color:inherit;box-sizing:border-box}
.ptw2-unit-section .tw-unit-results{display:grid;grid-template-columns:repeat(auto-fill,minmax(92px,1fr));gap:.5rem;max-height:390px;padding:.2rem;border:0;border-radius:0}
.ptw2-unit-section .tw-unit-result{width:100%;height:124px;min-width:0;border-radius:9px;background:rgba(127,140,160,.055);transition:border-color .15s,background .15s}
.ptw2-unit-section .tw-unit-result:hover{border-color:var(--ptw2-accent);background:rgba(85,120,216,.1)}
.ptw2-unit-section .tw-unit-result .tw-portrait-slot{height:110px;align-items:flex-start}
.ptw2-unit-section .tw-unit-result .portrait-container{width:72px;flex:0 0 72px}
.ptw2-unit-section .tw-unit-result .portrait-name{left:0;width:100%;font-size:10px;line-height:1.1;white-space:normal;overflow:hidden;display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;}
.ptw2-datacron-filter{display:flex;align-items:center;gap:.4rem;font-size:.7rem;white-space:nowrap}
.ptw2-datacron-filter select{width:auto;min-width:65px;margin:0;padding:.35rem .5rem}
.ptw2-datacron-section .tw-datacron-list{max-height:230px;border:0;padding:.2rem;gap:.55rem}
.ptw2-datacron-section .tw-datacron-card{border:2px solid var(--ptw2-border);border-radius:9px;background:rgba(127,140,160,.045);transition:border-color .15s,background .15s}
.ptw2-datacron-section .tw-datacron-card.selected{border-color:var(--ptw2-accent);background:rgba(85,120,216,.12)}
.ptw2-datacron-section .tw-datacron-card:hover{border-color:var(--ptw2-accent)}
.ptw2-composition-panel .tw-selected-unit button{top:-.25rem;right:-.25rem}
@media(max-width:850px){.ptw2-composition-layout{grid-template-columns:1fr}.ptw2-composition-panel{position:static}.ptw2-composition-panel .tw-selected-team{flex-direction:row;align-items:flex-start;width:max-content;min-width:100%}.ptw2-composition-panel .tw-selected-units{display:flex;flex-wrap:nowrap;width:max-content;min-width:120px}.ptw2-composition-panel .tw-portrait-slot,.ptw2-composition-panel .tw-selected-unit{width:100px;height:95px;flex:0 0 100px}.ptw2-composition-panel .tw-selected-datacron{width:95px;flex:0 0 95px}}
@media(max-width:480px){.ptw2-team-builder{padding:.65rem!important}.ptw2-composition-panel,.ptw2-unit-section,.ptw2-datacron-section{padding:.7rem}.ptw2-unit-section .tw-unit-results{grid-template-columns:repeat(3,minmax(0,1fr));gap:.35rem}.ptw2-unit-section .tw-unit-result{height:132px}.ptw2-unit-section .tw-unit-result .tw-portrait-slot{height:116px}.ptw2-picker-heading{align-items:flex-start}.ptw2-datacron-filter{font-size:.65rem}}

</style>

<style>
/* Team state styling: deployed, ready-to-push and ready-to-import. */
.ptw2-current-teams .tw-zone > .tw-team:not(.proposed) {
    background: #fff;
    color: #222;
    border: 1px solid rgba(0,0,0,.12);
    border-radius: 9px;
    padding: .65rem;
}
.ptw2-current-teams .tw-zone > .tw-team.proposed {
    background: #fff4cc;
    color: #29251a;
    border: 1px solid #e8d48a;
    border-radius: 9px;
    padding: .65rem;
}
.ptw2-current-teams .tw-team-proposed-header {
    margin: 0 0 .45rem;
    font-size: .72rem;
    font-weight: 750;
    color: #725b13;
}
.ptw2-current-teams .tw-proposed-team-row,
.ptw2-current-teams .tw-import-team-row {
    display: flex;
    width: max-content;
    min-width: 100%;
    align-items: center;
    gap: .75rem;
}
.ptw2-current-teams .tw-proposed-team-row > .tw-team-portraits,
.ptw2-current-teams .tw-import-team-row > .tw-team-portraits {
    flex: 1 1 auto;
    min-width: 0;
    overflow-x: auto;
}
/* The proposed team's outer card supplies the single yellow frame.
   Keep the inner scrolling row transparent so it does not create a second frame. */
.ptw2-current-teams .tw-team.proposed .tw-team-slider,
.ptw2-current-teams .tw-team.proposed .tw-proposed-team-row,
.ptw2-current-teams .tw-team.proposed .tw-team-portraits {
    background: transparent;
}
/* Proposed teams use only the outer .tw-team-slider as their scrollport.
   Keep portraits at their natural width and leave a little breathing room
   before the action buttons, so there is no nested portrait scrollbar. */
.ptw2-current-teams .tw-team.proposed .tw-proposed-team-row {
    width: max-content;
    min-width: max-content;
    gap: 1.25rem;
    padding-right: .5rem;
}
.ptw2-current-teams .tw-team.proposed .tw-proposed-team-row > .tw-team-portraits {
    flex: 0 0 auto;
    width: max-content;
    min-width: max-content;
    max-width: none;
    overflow: visible;
}
.ptw2-current-teams .tw-team.proposed .tw-team-actions {
    flex: 0 0 auto;
    margin-left: 0;
}
.ptw2-current-teams .tw-team-actions,
.ptw2-current-teams .tw-import-actions {
    display: flex;
    flex: 0 0 auto;
    align-items: center;
    justify-content: flex-end;
    flex-wrap: nowrap;
    gap: .4rem;
    margin-left: auto;
}
/* Historical import cards live outside .ptw2-current-teams.
   Keep the action stack after the complete portrait strip in the same
   horizontal scroll row, with enough separation to avoid covering units. */
#tw-import-teams .tw-team-slider > .tw-import-team-row {
    align-items: center;
    gap: 1.5rem;
    padding-right: 1rem;
}
#tw-import-teams .tw-team-slider > .tw-import-team-row > .tw-team-portraits {
    flex: 0 0 auto;
    width: max-content !important;
    min-width: max-content;
    max-width: none !important;
    overflow: visible;
}
#tw-import-teams .tw-import-actions {
    display: flex;
    flex: 0 0 auto;
    flex-direction: column;
    align-items: stretch;
    justify-content: center;
    gap: .35rem;
    margin: 0;
    transform: translateY(-.35rem);
}
#tw-import-teams .tw-import-actions button[hidden] {
    display: none !important;
}
.ptw2-current-teams .tw-team-actions button,
.ptw2-current-teams .tw-import-actions button {
    white-space: nowrap;
}
/* Team actions use the exact button treatment of the editor Add button,
   while sizing to their labels and staying in one right-aligned row. */
.ptw2-current-teams .ptw2-team-action {
    display: inline-block;
    width: auto;
    margin: 0;
    padding: .7rem 1rem;
    border-radius: 9px;
    font-weight: 750;
    line-height: 1.25;
}
.ptw2-current-teams .tw-import-team-row {
    padding: .65rem;
    border: 1px solid var(--ptw2-border);
    border-radius: 9px;
    background: var(--bs-card-bg, var(--bs-body-bg, #fff));
    color: var(--bs-body-color, inherit);
}
@media (max-width: 760px) {
    .ptw2-current-teams .tw-proposed-team-row,
    .ptw2-current-teams .tw-import-team-row {
        align-items: center;
        flex-direction: row;
    }
    .ptw2-current-teams .tw-team-actions,
    .ptw2-current-teams .tw-import-actions {
        width: auto;
        justify-content: flex-end;
    }
}
</style>

</head>
<body>
<div class="site-container">
    <div class="site-pusher">
        <?php include 'navbar.php'; ?>

        <div class="site-content">
            <div class="container">
                <?php include 'pheader.php'; ?>

<?php if ($isGuildMate||$isAdmin): ?>
<?php if (!$tw): ?>
                <div class="card">
                    No Territory War found for this player's current guild.
                </div>
<?php else: ?>
                <?php
                // Render the exact same TW map and scores as tw.php/twz.php.
                $twheader_no_navbar = true;
                include 'twheader.php';
                ?>

                <main class="ptw2-workspace">
<?php if ((int) ($tw['currentRound'] ?? -1) === 0): ?>
                    <header class="ptw2-intro">
                        <div>
                            <div class="ptw2-eyebrow">TERRITORY WAR · TEAM PLANNER</div>
                            <h2>Team deployment workspace</h2>
                            <p>Build teams, reuse squads from previous Territory Wars, then send your plan to the game.</p>
                        </div>
                        <div class="ptw2-intro-status">
                            <span class="ptw2-status-dot"></span>
                            <span>Pre-deployment planning</span>
                        </div>
                    </header>
<?php endif; ?>

                    <section class="ptw2-section ptw2-deployment-section" aria-labelledby="ptw2-deployment-title">
                        <div class="ptw2-section-heading">
                            <div>
                                <span class="ptw2-step">01</span>
                                <h3 id="ptw2-deployment-title">Deployment overview</h3>
                                <p>Your current TW squads and the teams prepared in this workspace.</p>
                            </div>
<?php if ((int) ($tw['currentRound'] ?? -1) === 0): ?>
                            <button type="button" class="tw-push-proposed ptw2-push" id="tw-push-proposed" style="display:none" disabled>
                                <span aria-hidden="true">↑</span> Push teams to game
                            </button>
<?php endif; ?>
                        </div>

                        <div class="ptw2-current-teams">
                            <div class="ptw2-subheading">
                                <h4>Teams already in the game</h4>
                                <span>Read-only · live TW data</span>
                            </div>
                            <div class="tw-zone-teams" id="tw-zone-teams">
<?php if (empty($ordered_squads_by_zone)): ?>
                                <div class="card" id="tw-no-teams">No teams found for this Territory War.</div>
<?php else: ?>
<?php foreach ($ordered_squads_by_zone as $zone_name => $zone_squads): ?>
                                <div class="card tw-zone">
                                    <?php $command_msg = $zones['home'][$zone_name]['commandMsg'] ?? ''; ?>
                                    <div class="tw-zone-header">
                                        <h4><?php echo htmlspecialchars($zone_name, ENT_QUOTES, 'UTF-8'); ?></h4>
                                        <?php if ($command_msg !== ''): ?>
                                        <span class="tw-zone-command"><?php echo htmlspecialchars($command_msg, ENT_QUOTES, 'UTF-8'); ?></span>
                                        <?php endif; ?>
                                    </div>
<?php foreach ($zone_squads as $squad): ?>
                                    <div class="tw-team">
                                        <div class="tw-team-slider"><div class="tw-team-portraits">
<?php
foreach ($squad['cells'] as $unit) {
    $def_parts = explode(':', (string) $unit['defId']);
    $unit_short_id = $def_parts[0];
    $unit_rarity = $rarity_values[$def_parts[1] ?? ''] ?? 7;
    $unit_alignment = $dict_units[$unit_short_id]['forceAlignment'] ?? 0;
    $unit_isShip = (int) ($dict_units[$unit_short_id]['combatType'] ?? 1) === 2;
    $unit_name = $dict_units[$unit_short_id]['name'] ?? $unit_short_id;
    $unit_gear = !empty($dict_units[$unit_short_id]) && $unit_isShip ? 0 : (int) $unit['tier'];
    display_portrait($unit_short_id, $unit_alignment, $unit_rarity, $unit_gear, $unit['unitRelicTier'], $unit['zetaCount'], $unit['omicronCount'], $unit_isShip, $unit_name, $unit_isShip && (int) $unit['cellIndex'] >= 4);
}
?>
<?php if (!empty($squad['datacron'])): ?>
                                            <?php display_datacron($squad['datacron'], $datacron_icons, $dict_categories, $dict_abilities, $FRE_FR, true); ?>
<?php endif; ?>
                                        </div></div>
                                    </div>
<?php endforeach; ?>
                                </div>
<?php endforeach; ?>
<?php endif; ?>
                            </div>
                        </div>
                    </section>

<?php if ((int) ($tw['currentRound'] ?? -1) === 0): ?>
                    <section class="ptw2-section ptw2-builder-section" aria-labelledby="ptw2-builder-title">
                        <div class="ptw2-section-heading">
                            <div>
                                <span class="ptw2-step">02</span>
                                <h3 id="ptw2-builder-title">Prepare your teams</h3>
                                <p>Create a squad from your roster or import one from a previous TW.</p>
                            </div>
                        </div>

                        <div class="ptw2-zone-toolbar">
                            <div class="ptw2-zone-picker">
                                <label for="tw-zone-select">Planning zone</label>
                                <select id="tw-zone-select">
<?php foreach ($tw_zones as $zone): ?>
                                    <option value="<?php echo htmlspecialchars($zone, ENT_QUOTES, 'UTF-8'); ?>"><?php echo htmlspecialchars($zone, ENT_QUOTES, 'UTF-8'); ?> · <?php echo $zone_team_counts[$zone]; ?> teams</option>
<?php endforeach; ?>
                                </select>
                            </div>
                            <div class="ptw2-zone-command">
                                <span>Zone order</span>
                                <div id="tw-zone-command-creator" class="tw-zone-command-creator">Select a zone to view its order.</div>
                            </div>
                        </div>

                        <div class="ptw2-builder-layout">
                            <aside class="ptw2-workflow-nav" aria-label="Team preparation">
                                <button type="button" class="tw-tab active" role="tab" aria-selected="true" aria-controls="tw-create-tab" id="tw-create-tab-button">
                                    <span class="ptw2-nav-icon">＋</span>
                                    <span><b>Create a team</b><small>Choose units and a datacron</small></span>
                                    <span class="ptw2-nav-chevron">›</span>
                                </button>
                                <button type="button" class="tw-tab" role="tab" aria-selected="false" aria-controls="tw-import-tab" id="tw-import-tab-button">
                                    <span class="ptw2-nav-icon">↶</span>
                                    <span><b>Import a team</b><small>Reuse a previous Territory War</small></span>
                                    <span class="ptw2-nav-chevron">›</span>
                                </button>
                                <div class="ptw2-workflow-note">
                                    <b>Planning tip</b>
                                    <p>Teams prepared here are not sent to the game until you choose “Push teams to game”.</p>
                                </div>
                            </aside>

                            <div class="ptw2-builder-content">
                                <section id="tw-create-tab" class="tw-tab-panel ptw2-panel" role="tabpanel" aria-labelledby="tw-create-tab-button">
                                    <div class="ptw2-panel-heading">
                                        <h4>Build a team</h4>
                                        <p>Select the units for the chosen zone. Fleet zones support a capital ship, line-up and reinforcements.</p>
                                    </div>
                                    <div class="card tw-team-creator ptw2-team-builder" id="create-team">
                                        <div id="tw-team-form">
                                            <div class="ptw2-composition-layout">
                                                <aside class="ptw2-composition-panel">
                                                    <div class="ptw2-composition-heading">
                                                        <div><b>Team composition</b><span id="tw-selected-count">0 / 5 units</span></div>
                                                        <span class="ptw2-live-indicator">LIVE PREVIEW</span>
                                                    </div>
                                                    <div class="tw-team-slider">
                                                        <div id="tw-selected-team" class="tw-selected-team">
                                                            <div id="tw-selected-units" class="tw-selected-units"></div>
                                                            <div id="tw-selected-datacron" class="tw-selected-datacron"></div>
                                                        </div>
                                                    </div>
                                                    <div id="tw-creator-limit" class="ptw2-creator-hint"></div>
                                                    <button type="button" id="tw-create-team" class="tw-add-team ptw2-create-action" disabled>Add team to B1</button>
                                                </aside>

                                                <div class="ptw2-selection-workspace">
                                                    <section class="ptw2-unit-section">
                                                        <div class="ptw2-picker-heading">
                                                            <div><b>Choose units</b><span>Search your roster and select the members of this team.</span></div>
                                                            <span id="tw-unit-result-count" class="ptw2-result-count"></span>
                                                        </div>
                                                        <label class="ptw2-search-wrap" for="tw-unit-search">
                                                            <input type="search" id="tw-unit-search" class="tw-unit-search" placeholder="Search characters or ships…" autocomplete="off">
                                                        </label>
                                                        <div id="tw-unit-results" class="tw-unit-results"></div>
                                                    </section>

                                                    <section id="tw-datacron-selector" class="ptw2-datacron-section">
                                                        <div class="ptw2-picker-heading">
                                                            <div><b>Choose a datacron</b><span>Optional · one datacron per squad</span></div>
                                                            <label class="ptw2-datacron-filter" for="tw-datacron-set">Set
                                                                <select id="tw-datacron-set">
                                                                    <option value="">All</option>
<?php
$player_datacron_sets = [];
foreach ($player_datacrons as $datacron) {
    $player_datacron_sets[(string) $datacron['setId']] = true;
}
ksort($player_datacron_sets, SORT_NUMERIC);
foreach (array_keys($player_datacron_sets) as $set_id):
?>
                                                                    <option value="<?php echo htmlspecialchars($set_id, ENT_QUOTES, 'UTF-8'); ?>"><?php echo htmlspecialchars($set_id, ENT_QUOTES, 'UTF-8'); ?></option>
<?php endforeach; ?>
                                                                </select>
                                                            </label>
                                                        </div>
                                                        <div id="tw-datacron-list" class="tw-datacron-list">
<?php foreach ($player_datacrons as $datacron): ?>
                                                            <button type="button" class="tw-datacron-card"
                                                                data-set-id="<?php echo htmlspecialchars((string) $datacron['setId'], ENT_QUOTES, 'UTF-8'); ?>"
                                                                data-datacron-id="<?php echo htmlspecialchars((string) $datacron['id'], ENT_QUOTES, 'UTF-8'); ?>"
                                                                title="Set <?php echo htmlspecialchars((string) $datacron['setId'], ENT_QUOTES, 'UTF-8'); ?>">
                                                                <?php echo $player_datacron_html[(string) $datacron['id']] ?? ''; ?>
                                                            </button>
<?php endforeach; ?>
                                                        </div>
                                                        <input type="hidden" id="tw-datacron-id" value="">
                                                    </section>
                                                </div>
                                            </div>
                                        </div>
                                    </div>
                                </section>

                                <section id="tw-import-tab" class="tw-tab-panel ptw2-panel" role="tabpanel" aria-labelledby="tw-import-tab-button" hidden>
                                    <div class="ptw2-panel-heading">
                                        <h4>Reuse a previous team</h4>
                                        <p>Choose one of your previous Territory Wars. Add a complete team or open a partial team in the creator to replace unavailable units.</p>
                                    </div>
                                    <div class="card tw-team-creator ptw2-import-card">
                                        <div class="tw-inline-select">
                                            <label for="tw-history-select"><b>Previous Territory War</b></label>
                                            <select id="tw-history-select">
<?php foreach ($tw_history_options as $history): ?>
                                                <option value="<?php echo (int) $history['id']; ?>"><?php echo htmlspecialchars(substr((string) $history['start_date'], 0, 10), ENT_QUOTES, 'UTF-8'); ?></option>
<?php endforeach; ?>
                                            </select>
                                        </div>
                                        <div id="tw-import-teams">
                                            <p>Select a previous Territory War to load its teams.</p>
                                        </div>
                                    </div>
                                </section>
                            </div>
                        </div>
                    </section>
<?php endif; ?>
                </main>

            </div>
<?php endif; ?>
<?php else: ?>
        You are not allowed to see TW data for this guild
<?php endif; //($isGuildMate||$isAdmin) ?>
        </div>

        <div class="site-cache" id="site-cache"></div>
    </div>
</div>
<script>
document.querySelectorAll('.tw-tab').forEach((tab) => {
    tab.addEventListener('click', () => {
        document.querySelectorAll('.tw-tab').forEach((item) => {
            const active = item === tab;
            item.classList.toggle('active', active);
            item.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        document.querySelectorAll('.tw-tab-panel').forEach((panel) => {
            panel.hidden = panel.id !== tab.getAttribute('aria-controls');
        });
        if (tab.getAttribute('aria-controls') === 'tw-import-tab' && historySelect) {
            loadHistoryTeams(historySelect.value);
        }
    });
});
const historySelect = document.getElementById('tw-history-select');
const historyTeamsContainer = document.getElementById('tw-import-teams');
const loadedHistoryTwIds = new Set();
const loadingHistoryTwIds = new Set();

async function loadHistoryTeams(twId) {
    if (!historyTeamsContainer || !twId || loadedHistoryTwIds.has(twId) || loadingHistoryTwIds.has(twId)) return;
    loadingHistoryTwIds.add(twId);
    historyTeamsContainer.innerHTML = '<p>Loading teams…</p>';
    try {
        const url = new URL(window.location.href);
        url.searchParams.set('action', 'load_tw_history');
        url.searchParams.set('tw_id', twId);
        const response = await fetch(url.toString(), {
            method: 'GET',
            credentials: 'same-origin',
            headers: { 'Accept': 'application/json' }
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Unable to load historical teams.');
        historyTeamsContainer.innerHTML = result.html || '<p>No teams found for this player in this Territory War.</p>';
        loadedHistoryTwIds.add(twId);
        document.dispatchEvent(new CustomEvent('tw-history-loaded'));
    } catch (error) {
        historyTeamsContainer.textContent = error.message || 'Unable to load historical teams.';
    } finally {
        loadingHistoryTwIds.delete(twId);
    }
}

if (historySelect) {
    historySelect.addEventListener('change', () => loadHistoryTeams(historySelect.value));
}
const twUnits = <?php echo json_encode($roster_units, JSON_HEX_TAG | JSON_HEX_AMP | JSON_HEX_APOS | JSON_HEX_QUOT); ?>;
const twDatacrons = <?php echo json_encode($player_datacron_html, JSON_HEX_TAG | JSON_HEX_AMP | JSON_HEX_APOS | JSON_HEX_QUOT); ?>;
const twPlayerDatacronIds = new Set(<?php echo json_encode($player_datacron_ids, JSON_HEX_TAG | JSON_HEX_AMP | JSON_HEX_APOS | JSON_HEX_QUOT); ?>);
const twZoneCommands = <?php
$creator_zone_commands = [];
foreach ($tw_zones as $zone) {
    $creator_zone_commands[$zone] = $zones['home'][$zone]['commandMsg'] ?? '';
}
echo json_encode($creator_zone_commands, JSON_HEX_TAG | JSON_HEX_AMP | JSON_HEX_APOS | JSON_HEX_QUOT);
?>;

const zoneTeamsContainer = document.getElementById('tw-zone-teams');
const pushProposedButton = document.getElementById('tw-push-proposed');
const pushCsrfToken = <?php echo json_encode($ptwPushCsrf, JSON_HEX_TAG | JSON_HEX_APOS | JSON_HEX_AMP | JSON_HEX_QUOT); ?>;
const canPushProposedTeams = <?php echo $isMyAllycodeConfirmed ? 'true' : 'false'; ?>;
const createTeamButton = document.getElementById('tw-create-team');
const noTeamsMessage = document.getElementById('tw-no-teams');

const zoneSelect = document.getElementById('tw-zone-select');
const unitSearch = document.getElementById('tw-unit-search');
const unitResults = document.getElementById('tw-unit-results');
const selectedDatacronContainer = document.getElementById('tw-selected-datacron');
const selectedUnitsContainer = document.getElementById('tw-selected-units');
const datacronSelector = document.getElementById('tw-datacron-selector');
const datacronFilter = document.getElementById('tw-datacron-set');
const datacronIdInput = document.getElementById('tw-datacron-id');
const datacronList = document.getElementById('tw-datacron-list');
const zoneCommandCreator = document.getElementById('tw-zone-command-creator');
const creatorLimit = document.getElementById('tw-creator-limit');

if (zoneSelect) {
    let selectedUnits = [];
    let selectedDatacronHtml = '';
    let proposedTeams = [];

    document.addEventListener('tw-history-loaded', refreshImportTeamAvailability);

    function refreshImportTeamAvailability() {
        // Units in the edit zone are released from their proposed team
        // and must be shown as available in historical imports.
        const unavailableIds = new Set();
        proposedTeams.forEach((team) => {
            (team.units || []).forEach((unitId) => unavailableIds.add(unitId));
        });

        document.querySelectorAll('#tw-import-teams').forEach((historyPanel) => {
            historyPanel.querySelectorAll('.tw-import-team-row').forEach((teamRow) => {
                const addButtons = teamRow.querySelectorAll('.tw-import-add');
                if (addButtons.length === 0) return;
                const addButton = addButtons[0];

                let imported;
                try {
                    imported = JSON.parse(addButton.dataset.team || '{}');
                } catch (e) {
                    addButtons.forEach((button) => { button.disabled = true; });
                    return;
                }

                // A historical datacron that is no longer in the player's
                // inventory must not be imported with the team.
                if (imported.datacronId && !twPlayerDatacronIds.has(String(imported.datacronId))) {
                    imported.datacronId = '';
                    imported.datacronHtml = '';
                    addButtons.forEach((button) => { button.dataset.team = JSON.stringify(imported); });
                    const staleDatacron = teamRow.querySelector('.tw-import-datacron');
                    if (staleDatacron) staleDatacron.remove();
                }

                const missingIds = (imported.units || []).filter((unitId) =>
                    !twUnits.some((unit) => unit.id === unitId)
                );
                const conflictingIds = (imported.units || []).filter((unitId) =>
                    unavailableIds.has(unitId)
                );
                const datacronUnavailable = !!imported.datacronId && proposedTeams.some((team) =>
                    String(team.datacronId || '') === String(imported.datacronId)
                );
                const importedDatacron = teamRow.querySelector('.tw-import-datacron');
                if (importedDatacron) {
                    importedDatacron.classList.toggle('tw-import-datacron-unavailable', datacronUnavailable);
                    importedDatacron.title = datacronUnavailable
                        ? 'Datacron is already assigned to a proposed team'
                        : '';
                }
                const blockedIds = new Set([...missingIds, ...conflictingIds]);
                const availableIds = (imported.units || []).filter((unitId) =>
                    twUnits.some((unit) => unit.id === unitId) && !unavailableIds.has(unitId)
                );

                teamRow.querySelectorAll('[data-unit-id]').forEach((unitElement) => {
                    const unitId = unitElement.dataset.unitId;
                    const blocked = blockedIds.has(unitId);
                    unitElement.classList.toggle('tw-import-unit-unavailable', blocked);
                    if (blocked) {
                        unitElement.title = (unitElement.dataset.baseTitle || unitElement.title || unitId)
                            + ' — unavailable in the create-team unit selector';
                    } else if (unitElement.dataset.baseTitle) {
                        unitElement.title = unitElement.dataset.baseTitle;
                    }
                });

                // A partially available historical team can still be brought
                // into the creator for editing, using only its available units.
                const partiallyAvailable = blockedIds.size > 0 && availableIds.length > 0;
                const addDisabled = (blockedIds.size > 0 && !partiallyAvailable) || datacronUnavailable;
                const addTitle = datacronUnavailable
                    ? 'Cannot add this team because its datacron is already assigned to a proposed team.'
                    : (partiallyAvailable
                        ? 'Import available characters into the team editor; unavailable characters will be skipped.'
                        : (blockedIds.size > 0
                            ? 'Cannot add this team because none of its characters are available.'
                            : ''));
                const editButton = teamRow.querySelector('.tw-import-edit');
                addButtons.forEach((button) => {
                    button.disabled = addDisabled;
                    button.title = button.classList.contains('tw-import-add-previous')
                        ? (addTitle || 'Add this team to the same zone used in the previous TW (' + imported.zone + ').')
                        : (addTitle || 'Add this team to the currently selected planning zone.');
                });
                if (editButton) {
                    // Keep Edit in the same enabled/disabled state as the
                    // Add actions so an unavailable historical team cannot
                    // be opened from this row either.
                    editButton.disabled = addDisabled;
                    editButton.title = addDisabled
                        ? addTitle
                        : 'Open this historical team in the creator; unavailable units will be omitted.';
                }
            });
        updateImportTargetZoneLabels();
        });
    }

    function fleetZone() {
        return zoneSelect.value === 'F1' || zoneSelect.value === 'F2';
    }

    function renderSelected() {
        selectedUnitsContainer.innerHTML = '';
        selectedUnits.forEach((unitId, index) => {
            const unit = twUnits.find((entry) => entry.id === unitId);
            if (!unit) return;

            const wrapper = document.createElement('div');
            wrapper.className = 'tw-selected-unit';
            wrapper.dataset.index = String(index);

            const fleet = fleetZone();
            const isCapital = fleet && index === 0;

            if (fleet && index >= 4) {
                wrapper.classList.add('tw-fleet-reinforcement');
            }

            // The capital ship must remain first and cannot be dragged.
            wrapper.draggable = !isCapital;
            if (!isCapital) {
                wrapper.addEventListener('dragstart', (event) => {
                    event.dataTransfer.effectAllowed = 'move';
                    event.dataTransfer.setData('text/plain', String(index));
                    wrapper.classList.add('tw-dragging');
                });
                wrapper.addEventListener('dragend', () => {
                    wrapper.classList.remove('tw-dragging');
                });
            }

            wrapper.addEventListener('dragover', (event) => {
                event.preventDefault();

                const sourceIndex = Number(event.dataTransfer.getData('text/plain'));
                const targetIndex = Number(wrapper.dataset.index);

                if (!Number.isInteger(sourceIndex) || sourceIndex === targetIndex) return;
                if (fleet && (sourceIndex === 0 || targetIndex === 0)) return;

                event.dataTransfer.dropEffect = 'move';
            });

            wrapper.addEventListener('drop', (event) => {
                event.preventDefault();

                const sourceIndex = Number(event.dataTransfer.getData('text/plain'));
                const targetIndex = Number(wrapper.dataset.index);

                if (!Number.isInteger(sourceIndex) || !Number.isInteger(targetIndex)) return;
                if (sourceIndex === targetIndex) return;
                if (fleet && (sourceIndex === 0 || targetIndex === 0)) return;

                const [movedUnit] = selectedUnits.splice(sourceIndex, 1);
                selectedUnits.splice(targetIndex, 0, movedUnit);

                renderSelected();
                renderResults();
            });

            const portrait = document.createElement('div');
            portrait.className = 'tw-portrait-slot';
            portrait.innerHTML = unit.portrait;
            portrait.title = unit.name;
            wrapper.appendChild(portrait);

            const remove = document.createElement('button');
            remove.type = 'button';
            remove.textContent = '×';
            remove.title = 'Remove ' + unit.name;
            remove.addEventListener('click', () => {
                selectedUnits.splice(index, 1);
                renderSelected();
                renderResults();
            });
            wrapper.appendChild(remove);
            selectedUnitsContainer.appendChild(wrapper);
        });
        const unitLimit = fleetZone() ? 8 : 5;
        const selectedCount = document.getElementById('tw-selected-count');
        if (selectedCount) selectedCount.textContent = selectedUnits.length + ' / ' + unitLimit + ' units';
        if (createTeamButton) {
            createTeamButton.textContent = 'Add team to ' + zoneSelect.value;
            createTeamButton.disabled = selectedUnits.length === 0;
        }

        if (selectedDatacronContainer) {
            selectedDatacronContainer.innerHTML = '';
            const datacronId = datacronIdInput ? datacronIdInput.value : '';
            const datacronHtml = datacronId ? (twDatacrons[datacronId] || selectedDatacronHtml) : '';
            if (datacronHtml) {
                const datacron = document.createElement('div');
                datacron.className = 'tw-selected-datacron-item';
                datacron.innerHTML = datacronHtml;

                const removeDatacron = document.createElement('button');
                removeDatacron.type = 'button';
                removeDatacron.textContent = '×';
                removeDatacron.title = 'Remove datacron';
                removeDatacron.addEventListener('click', () => {
                    datacronIdInput.value = '';
                    selectedDatacronHtml = '';
                    datacronList.querySelectorAll('.tw-datacron-card').forEach((item) => item.classList.remove('selected'));
                    renderSelected();
                });
                datacron.appendChild(removeDatacron);
                selectedDatacronContainer.appendChild(datacron);
            }
        }

    }

    function scrollSelectedTeamToEnd() {
        const slider = document.querySelector('#tw-create-tab .tw-team-slider');
        if (!slider) return;

        requestAnimationFrame(() => {
            slider.scrollTo({
                left: slider.scrollWidth,
                behavior: 'smooth'
            });
        });
    }

    function renderResults() {
        const fleet = fleetZone();
        const max = fleet ? 8 : 5;
        const search = unitSearch.value.trim().toLowerCase();
        unitResults.innerHTML = '';

        twUnits
            .filter((unit) => fleet ? unit.isShip : !unit.isShip)
            .filter((unit) => {
                if (!search) return true;

                const searchableMetadata = Array.isArray(unit.searchMetadata)
                    ? unit.searchMetadata.join(' ')
                    : '';

                return (unit.name + ' ' + searchableMetadata)
                    .toLocaleLowerCase()
                    .includes(search);
            })
            .filter((unit) => !selectedUnits.includes(unit.id))
            .filter((unit) => !proposedTeams.some((team) => team.units.includes(unit.id)))
            .filter((unit) => !fleet || (selectedUnits.length === 0 ? unit.isCapital : !unit.isCapital))
            .slice(0, 100)
            .forEach((unit) => {
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'tw-unit-result';

                const portraitWrapper = document.createElement('div');
                portraitWrapper.className = 'tw-portrait-slot';
                portraitWrapper.innerHTML = unit.portrait;
                portraitWrapper.title = unit.name;
                button.appendChild(portraitWrapper);

                button.title = unit.name;

                button.addEventListener('click', () => {
                    if (selectedUnits.length >= max) return;
                    if (fleet && selectedUnits.length === 0 && !unit.isCapital) return;
                    if (fleet && selectedUnits.length > 0 && unit.isCapital) return;
                    selectedUnits.push(unit.id);
                    renderSelected();
                    scrollSelectedTeamToEnd();
                    renderResults();
                });
                unitResults.appendChild(button);
            });
        const resultCount = document.getElementById('tw-unit-result-count');
        if (resultCount) resultCount.textContent = unitResults.children.length + ' available';

    }

    function updateDatacrons() {
        const selectedSet = datacronFilter ? datacronFilter.value : '';
        if (!datacronList) return;

        let previousSet = null;
        datacronList.querySelectorAll('.tw-datacron-card').forEach((card) => {
            const visible = (!selectedSet || card.dataset.setId === selectedSet)
                && card.dataset.datacronId !== String(datacronIdInput.value || '')
                && !proposedTeams.some((team) => String(team.datacronId || '') === String(card.dataset.datacronId));
            card.style.display = visible ? 'block' : 'none';

            if (visible && !selectedSet && previousSet !== null && previousSet !== card.dataset.setId) {
                card.classList.add('tw-datacron-new-set');
            } else {
                card.classList.remove('tw-datacron-new-set');
            }

            if (visible) {
                previousSet = card.dataset.setId;
            }
        });
    }

    if (datacronList) {
        datacronList.querySelectorAll('.tw-datacron-card').forEach((card) => {
            card.addEventListener('click', () => {
                // Do not allow selecting a datacron already assigned either
                // to another proposed team or to the team currently in edit.
                if (String(datacronIdInput.value || '') === String(card.dataset.datacronId)
                    || proposedTeams.some((team) => String(team.datacronId || '') === String(card.dataset.datacronId))) {
                    return;
                }
                datacronList.querySelectorAll('.tw-datacron-card').forEach((item) => item.classList.remove('selected'));
                card.classList.add('selected');
                datacronIdInput.value = card.dataset.datacronId;
                selectedDatacronHtml = '';
                renderSelected();
                scrollSelectedTeamToEnd();
                updateDatacrons();
            });
        });
    }

    if (datacronFilter) {
        datacronFilter.addEventListener('change', updateDatacrons);
    }

    function updateZoneCounts() {
        const baseCounts = <?php echo json_encode($zone_team_counts); ?>;

        zoneSelect.querySelectorAll('option').forEach((option) => {
            const zone = option.value;
            const proposedCount = proposedTeams.filter((team) => team.zone === zone).length;
            option.textContent = zone + ' (' + ((baseCounts[zone] || 0) + proposedCount) + ')';
        });
    }

    function getZoneCard(zone) {
        let card = zoneTeamsContainer.querySelector('[data-tw-zone="' + zone + '"]');
        if (card) return card;

        card = document.createElement('div');
        card.className = 'card tw-zone';
        card.dataset.twZone = zone;

        const header = document.createElement('div');
        header.className = 'tw-zone-header';

        const title = document.createElement('h4');
        title.textContent = zone;
        header.appendChild(title);

        const command = document.createElement('span');
        command.className = 'tw-zone-command';
        command.textContent = twZoneCommands[zone] || '';
        if (command.textContent) header.appendChild(command);

        card.appendChild(header);
        zoneTeamsContainer.appendChild(card);
        return card;
    }

    function renderProposedTeams() {
        proposedTeams.forEach((team) => {
            if (team.element && team.element.isConnected) return;

            const zoneCard = getZoneCard(team.zone);
            const teamElement = document.createElement('div');
            teamElement.className = 'tw-team proposed';
            teamElement.dataset.proposedId = team.id;

            const header = document.createElement('div');
            header.className = 'tw-team-proposed-header';

            const label = document.createElement('span');
            label.textContent = 'Proposed team';
            header.appendChild(label);
            teamElement.appendChild(header);

            const teamSlider = document.createElement('div');
            teamSlider.className = 'tw-team-slider';
            const teamRow = document.createElement('div');
            teamRow.className = 'tw-proposed-team-row';
            const portraits = document.createElement('div');
            portraits.className = 'tw-team-portraits';

            team.units.forEach((unitId, index) => {
                const unit = (team.unitData || []).find((entry) => entry.id === unitId) || twUnits.find((entry) => entry.id === unitId);
                if (!unit) return;

                const portrait = document.createElement('div');
                portrait.innerHTML = unit.portrait;
                portrait.title = unit.name;

                // Fleet reinforcements are cells 4-7 in My TW teams and
                // use the same smaller portrait treatment there.
                if ((team.zone === 'F1' || team.zone === 'F2') && index >= 4) {
                    portrait.classList.add('tw-fleet-reinforcement');
                }

                portraits.appendChild(portrait);
            });

            if (team.datacronId && (team.datacronHtml || twDatacrons[team.datacronId])) {
                const datacron = document.createElement('div');
                datacron.innerHTML = team.datacronHtml || twDatacrons[team.datacronId];
                portraits.appendChild(datacron);
            }

            teamRow.appendChild(portraits);

            const actions = document.createElement('div');
            actions.className = 'tw-team-actions';
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.className = 'tw-team-delete ptw2-create-action ptw2-team-action';
            remove.textContent = 'Delete';
            remove.title = 'Delete proposed team';
            remove.addEventListener('click', () => deleteProposedTeam(team.id));
            actions.appendChild(remove);

            const edit = document.createElement('button');
            edit.type = 'button';
            edit.className = 'tw-team-edit ptw2-create-action ptw2-team-action';
            edit.textContent = 'Edit';
            edit.title = 'Edit proposed team';
            edit.addEventListener('click', () => editProposedTeam(team.id));
            actions.appendChild(edit);

            teamRow.appendChild(actions);
            teamSlider.appendChild(teamRow);
            teamElement.appendChild(teamSlider);
            zoneCard.appendChild(teamElement);
            team.element = teamElement;
        });

        if (noTeamsMessage) {
            noTeamsMessage.style.display = zoneTeamsContainer.querySelector('.tw-team')
                ? 'none'
                : 'block';
        }

        pushProposedButton.style.display = canPushProposedTeams && proposedTeams.length > 0 ? 'block' : 'none';
        pushProposedButton.disabled = !canPushProposedTeams || proposedTeams.length === 0;
        updateZoneCounts();
        refreshImportTeamAvailability();
    }

    function deleteProposedTeam(teamId) {
        const index = proposedTeams.findIndex((team) => team.id === teamId);
        if (index < 0) return;

        const team = proposedTeams[index];
        const zone = team.zone;
        if (team.element) team.element.remove();
        proposedTeams.splice(index, 1);

        const zoneCard = zoneTeamsContainer.querySelector('[data-tw-zone="' + zone + '"]');
        if (zoneCard && !zoneCard.querySelector('.tw-team')) {
            zoneCard.remove();
        }

        renderProposedTeams();
        renderResults();
        updateDatacrons();
    }

    function editProposedTeam(teamId) {
        const index = proposedTeams.findIndex((team) => team.id === teamId);
        if (index < 0) return;

        const team = proposedTeams[index];
        const oldZone = team.zone;
        if (team.element) team.element.remove();
        proposedTeams.splice(index, 1);

        const oldZoneCard = zoneTeamsContainer.querySelector('[data-tw-zone="' + oldZone + '"]');
        if (oldZoneCard && !oldZoneCard.querySelector('.tw-team')) oldZoneCard.remove();

        zoneSelect.value = team.zone;
        selectedUnits = [...team.units];
        datacronIdInput.value = team.datacronId || '';
        selectedDatacronHtml = team.datacronHtml || '';
        if (datacronList) {
            datacronList.querySelectorAll('.tw-datacron-card').forEach((card) => {
                card.classList.toggle('selected', card.dataset.datacronId === datacronIdInput.value);
            });
        }

        updateCreator();
        renderSelected();
        renderResults();
        updateDatacrons();
        renderProposedTeams();
        refreshImportTeamAvailability();
        document.getElementById('tw-create-tab-button').click();
    }

    function createProposedTeam() {
        const fleet = fleetZone();
        const max = fleet ? 8 : 5;

        if (selectedUnits.length === 0 || selectedUnits.length > max) return;

        const team = {
            id: (window.crypto && crypto.randomUUID)
                ? crypto.randomUUID()
                : String(Date.now()) + '-' + Math.random(),
            zone: zoneSelect.value,
            units: [...selectedUnits],
            unitData: selectedUnits.map((unitId) => twUnits.find((entry) => entry.id === unitId)).filter(Boolean),
            datacronId: fleet ? '' : (datacronIdInput.value || ''),
            datacronHtml: fleet ? '' : (selectedDatacronHtml || twDatacrons[datacronIdInput.value] || ''),
            element: null
        };

        proposedTeams.push(team);

        selectedUnits = [];
        datacronIdInput.value = '';
        selectedDatacronHtml = '';

        if (datacronList) {
            datacronList.querySelectorAll('.tw-datacron-card')
                .forEach((item) => item.classList.remove('selected'));
        }

        renderSelected();
        renderResults();
        updateDatacrons();
        renderProposedTeams();
    }

    async function pushProposedTeams() {
        if (!canPushProposedTeams || proposedTeams.length === 0 || pushProposedButton.disabled) return;
        const teamsToPush = proposedTeams.map((team) => ({ zone: team.zone, units: [...team.units], datacronId: team.datacronId || '' }));
        if (!window.confirm('Push ' + teamsToPush.length + ' proposed team(s) to the game? This will deploy their units and cannot be undone from this page.')) return;

        const modal = document.getElementById('tw-push-progress-modal');
        const message = document.getElementById('tw-push-progress-message');
        const count = document.getElementById('tw-push-progress-count');
        const bar = document.getElementById('tw-push-progress-bar');
        const total = teamsToPush.length;
        let completed = 0;
        let finalResult = null;
        const updateProgress = (value, text) => {
            completed = Math.max(completed, Math.min(total, Number(value) || 0));
            count.textContent = completed + ' / ' + total + ' teams';
            bar.style.width = (completed / total * 100) + '%';
            if (text) message.textContent = text;
        };

        pushProposedButton.disabled = true;
        const originalText = pushProposedButton.textContent;
        pushProposedButton.textContent = 'Pushing teams...';
        modal.classList.add('visible');
        modal.setAttribute('aria-hidden', 'false');
        updateProgress(0, 'Connecting to the game...');
        try {
            const requestUrl = new URL(window.location.href);
            requestUrl.searchParams.set('action', 'push_proposed_teams');
            const response = await fetch(requestUrl.toString(), {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ csrf: pushCsrfToken, teams: teamsToPush })
            });
            if (!response.ok) {
                const body = await response.json().catch(() => ({}));
                throw new Error(body.err_txt || 'Unable to start team deployment.');
            }
            if (!response.body || !response.body.getReader) throw new Error('Progress streaming is not supported by this browser.');
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';
            while (true) {
                const part = await reader.read();
                if (part.done) break;
                buffer += decoder.decode(part.value, {stream:true});
                const lines = buffer.split('\n');
                buffer = lines.pop();
                for (const line of lines) {
                    if (!line.trim()) continue;
                    const event = JSON.parse(line);
                    if (event.type === 'progress') updateProgress(event.completed, 'Deploying team ' + event.completed + ' of ' + total + (event.unit ? ' (' + event.unit + ')' : '') + '...');
                    if (event.type === 'stage') updateProgress(event.completed, event.message || 'Refreshing TW status...');
                    if (event.type === 'complete' || event.type === 'error') finalResult = event;
                }
            }
            if (buffer.trim()) {
                const event = JSON.parse(buffer);
                if (event.type === 'complete' || event.type === 'error') finalResult = event;
            }
            if (!finalResult || Number(finalResult.err_code) !== 0) {
                const done = finalResult ? Number(finalResult.completed || completed) : completed;
                const errorMessage = (finalResult && finalResult.err_txt) || 'Deployment ended without confirmation.';
                if (done > 0 && finalResult && finalResult.refreshed) {
                    alert(errorMessage + ' ' + done + ' team(s) were deployed. The page will now refresh with the latest game data.');
                    window.location.reload();
                    return;
                }
                throw new Error(errorMessage + (done ? ' ' + done + ' team(s) were deployed before the error.' : ''));
            }
            updateProgress(total, 'Teams confirmed. Refreshing the page...');
            window.location.reload();
        } catch (error) {
            modal.classList.remove('visible');
            modal.setAttribute('aria-hidden', 'true');
            alert('Could not push proposed teams: ' + (error && error.message ? error.message : 'Unknown error.'));
            pushProposedButton.disabled = false;
            pushProposedButton.textContent = originalText;
        }
    }
    function updateCreator(previousFleet) {
        const fleet = fleetZone();
        const fleetStatusChanged = previousFleet !== undefined && previousFleet !== fleet;

        // Only reset the current selection when switching between fleet and
        // non-fleet zones. Switching between zones of the same type keeps it.
        if (fleetStatusChanged) {
            selectedUnits = [];
            datacronIdInput.value = '';

            if (datacronList) {
                datacronList.querySelectorAll('.tw-datacron-card')
                    .forEach((item) => item.classList.remove('selected'));
            }
        }

        datacronSelector.style.display = fleet ? 'none' : 'block';
        zoneCommandCreator.textContent = twZoneCommands[zoneSelect.value] || '';
        creatorLimit.textContent = fleet
            ? 'Fleet: select 1 capital ship, up to 3 line-up ships, then up to 4 reinforcements.'
            : 'Non-fleet: select up to 5 characters.';
        selectedUnits = selectedUnits.filter((unitId) => {
            const unit = twUnits.find((entry) => entry.id === unitId);
            return unit && (fleet ? unit.isShip : !unit.isShip);
        });
        if (selectedUnits.length > (fleet ? 8 : 5)) {
            selectedUnits.length = fleet ? 8 : 5;
        }
        renderSelected();
        renderResults();
        updateDatacrons();
        refreshImportTeamAvailability();
    }

    let previousFleetStatus = fleetZone();

    if (historyTeamsContainer) {
        historyTeamsContainer.addEventListener('click', (event) => {
            const button = event.target.closest('.tw-import-add, .tw-import-edit');
            if (!button || !historyTeamsContainer.contains(button)) return;
            button.blur();
            let imported;
            try { imported = JSON.parse(button.dataset.team || '{}'); } catch (e) { return; }
            if (!Array.isArray(imported.units) || imported.units.length === 0) return;

            const isEdit = button.classList.contains('tw-import-edit');
            const targetZone = button.classList.contains('tw-import-add-previous')
                ? imported.zone
                : zoneSelect.value;
            const unavailableIds = new Set();
            proposedTeams.forEach((team) => (team.units || []).forEach((unitId) => unavailableIds.add(unitId)));
            const missingIds = imported.units.filter((unitId) =>
                !twUnits.some((unit) => unit.id === unitId)
            );
            const conflictingIds = imported.units.filter((unitId) => unavailableIds.has(unitId));
            const availableIds = imported.units.filter((unitId) =>
                twUnits.some((unit) => unit.id === unitId) && !unavailableIds.has(unitId)
            );

            if (isEdit) {
                // Editing always opens the historical team in the creator.
                // Unavailable units are omitted so the user can replace them.
                selectedUnits = availableIds;
                const datacronStillAvailable = imported.datacronId
                    && twDatacrons[imported.datacronId]
                    && !proposedTeams.some((team) => String(team.datacronId || '') === String(imported.datacronId));
                datacronIdInput.value = datacronStillAvailable ? imported.datacronId : '';
                selectedDatacronHtml = datacronStillAvailable
                    ? (imported.datacronHtml || twDatacrons[imported.datacronId])
                    : '';
                if (datacronList) {
                    datacronList.querySelectorAll('.tw-datacron-card').forEach((card) => {
                        card.classList.toggle('selected', card.dataset.datacronId === datacronIdInput.value);
                    });
                }
                updateCreator();
                renderSelected();
                renderResults();
                updateDatacrons();
                refreshImportTeamAvailability();
                document.getElementById('tw-create-tab-button').click();
                return;
            }

            // Add imports the team directly into either the selected zone
            // or the zone where it was deployed in the previous TW.
            if (missingIds.length > 0 || conflictingIds.length > 0) {
                if (availableIds.length === 0) return;
                selectedUnits = availableIds;
                const datacronStillAvailable = imported.datacronId
                    && twDatacrons[imported.datacronId]
                    && !proposedTeams.some((team) => String(team.datacronId || '') === String(imported.datacronId));
                datacronIdInput.value = datacronStillAvailable ? imported.datacronId : '';
                selectedDatacronHtml = datacronStillAvailable
                    ? (imported.datacronHtml || twDatacrons[imported.datacronId])
                    : '';
                if (datacronList) {
                    datacronList.querySelectorAll('.tw-datacron-card').forEach((card) => {
                        card.classList.toggle('selected', card.dataset.datacronId === datacronIdInput.value);
                    });
                }
                updateCreator();
                renderSelected();
                renderResults();
                updateDatacrons();
                refreshImportTeamAvailability();
                document.getElementById('tw-create-tab-button').click();
                return;
            }

            proposedTeams.push({
                id: (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : String(Date.now()) + '-' + Math.random(),
                zone: targetZone,
                units: imported.units,
                unitData: imported.unitData || [],
                datacronId: imported.datacronId || '',
                datacronHtml: imported.datacronHtml || '',
                element: null
            });
            renderProposedTeams();
            renderResults();
            updateDatacrons();
            refreshImportTeamAvailability();
        });
    }

    createTeamButton.addEventListener('click', createProposedTeam);
    pushProposedButton.addEventListener('click', pushProposedTeams);

    function updateImportTargetZoneLabels() {
        if (!historyTeamsContainer) return;
        historyTeamsContainer.querySelectorAll('.tw-import-team-row').forEach((teamRow) => {
            const selectedButton = teamRow.querySelector('.tw-import-add-selected');
            const previousButton = teamRow.querySelector('.tw-import-add-previous');
            if (selectedButton) {
                const label = selectedButton.querySelector('.tw-import-target-zone');
                if (label) label.textContent = zoneSelect.value;
            }
            if (selectedButton && previousButton) {
                let imported = {};
                try {
                    imported = JSON.parse(selectedButton.dataset.team || '{}');
                } catch (e) {
                    imported = {};
                }
                // The two actions are identical when the selected planning
                // zone is already the zone used in the previous TW.
                previousButton.hidden = String(imported.zone || '') === String(zoneSelect.value || '');
            }
        });
    }

    zoneSelect.addEventListener('change', () => {
        const currentFleetStatus = fleetZone();
        updateCreator(previousFleetStatus);
        previousFleetStatus = currentFleetStatus;
        updateImportTargetZoneLabels();
    });
    updateImportTargetZoneLabels();
    unitSearch.addEventListener('input', renderResults);
    updateCreator();
    updateZoneCounts();
    renderProposedTeams();
    refreshImportTeamAvailability();
}
</script>
<script>
(() => {
    // Mobile browsers normally show the image context menu on a long press.
    // Replace it for datacrons with the same ability text used by the desktop
    // image title tooltip.
    let pressTimer = null;
    let activePointerId = null;
    let startX = 0;
    let startY = 0;
    let touchTooltip = null;
    let hideTimer = null;

    function getTooltip() {
        if (!touchTooltip) {
            touchTooltip = document.createElement('div');
            touchTooltip.className = 'tw-datacron-touch-tooltip';
            touchTooltip.setAttribute('role', 'tooltip');
            document.body.appendChild(touchTooltip);
        }
        return touchTooltip;
    }

    function hideTooltip() {
        if (touchTooltip) touchTooltip.style.display = 'none';
        if (hideTimer) {
            clearTimeout(hideTimer);
            hideTimer = null;
        }
    }

    function showTooltip(target, x, y) {
        const content = target.getAttribute('title');
        if (!content || !content.trim()) return;
        const tooltip = getTooltip();
        tooltip.textContent = content.replace(/&#013;/g, '\n');
        tooltip.style.display = 'block';
        const margin = 10;
        const rect = tooltip.getBoundingClientRect();
        const left = Math.max(margin, Math.min(x - rect.width / 2, window.innerWidth - rect.width - margin));
        let top = y - rect.height - 16;
        if (top < margin) top = Math.min(y + 18, window.innerHeight - rect.height - margin);
        tooltip.style.left = left + 'px';
        tooltip.style.top = Math.max(margin, top) + 'px';
        hideTimer = setTimeout(hideTooltip, 6000);
    }

    document.addEventListener('pointerdown', (event) => {
        const image = event.target.closest('.datacron-display img.datacron-background');
        if (!image || event.pointerType !== 'touch') {
            hideTooltip();
            return;
        }
        activePointerId = event.pointerId;
        startX = event.clientX;
        startY = event.clientY;
        clearTimeout(pressTimer);
        pressTimer = setTimeout(() => {
            showTooltip(image, startX, startY);
            pressTimer = null;
        }, 500);
    }, { passive: true });

    document.addEventListener('pointermove', (event) => {
        if (pressTimer === null || event.pointerId !== activePointerId) return;
        if (Math.hypot(event.clientX - startX, event.clientY - startY) > 12) {
            clearTimeout(pressTimer);
            pressTimer = null;
        }
    }, { passive: true });

    function cancelPress(event) {
        if (event && activePointerId !== null && event.pointerId !== activePointerId) return;
        if (pressTimer !== null) {
            clearTimeout(pressTimer);
            pressTimer = null;
        }
        activePointerId = null;
    }
    document.addEventListener('pointerup', cancelPress, { passive: true });
    document.addEventListener('pointercancel', cancelPress, { passive: true });

    document.addEventListener('contextmenu', (event) => {
        if (event.target.closest('.datacron-display img.datacron-background')) {
            event.preventDefault();
        }
    });
})();
</script>
<div id="tw-push-progress-modal" class="tw-push-modal" role="dialog" aria-modal="true" aria-hidden="true">
<div class="tw-push-modal-content"><h3>Deploying TW teams</h3><p id="tw-push-progress-message">Preparing deployment...</p>
<div class="tw-push-progress-track"><div id="tw-push-progress-bar" class="tw-push-progress-bar"></div></div>
<p id="tw-push-progress-count">0 / 0 teams</p></div></div>
</body>
<?php include 'sitefooter.php'; ?>
</html>

