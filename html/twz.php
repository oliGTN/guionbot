<?php
// server should keep session data for AT LEAST 1 hour
ini_set('session.gc_maxlifetime', 3600*24*7);
// each client should remember their session id for EXACTLY 1 hour
session_set_cookie_params(3600*24*7);
// Start the session to check if the user is logged in
session_start();

require 'guionbotdb.php';  // Include the database connection for guionbotdb
include 'gvariables.php';

// Perform the navbar OAuth redirect check before any page output.
if (!isset($_SESSION['user_id']) && isset($_COOKIE['discord_access_token'])) {
    $return_path = $_SERVER['REQUEST_URI'] ?? '/';
    if (
        !is_string($return_path)
        || $return_path === ''
        || $return_path[0] !== '/'
        || substr($return_path, 0, 2) === '//'
        || strpos($return_path, '\\') !== false
        || preg_match('/[\\x00-\\x1F\\x7F]/', $return_path)
    ) {
        $return_path = '/';
    }
    header('Location: init-oauth.php?return=' . rawurlencode($return_path));
    exit();
}

// Check if the user is logged in and if the user is an admin
$isAdmin = isset($_SESSION['admin']) && $_SESSION['admin'];

$my_ally_codes = isset($_SESSION['allyCodes']) && is_array($_SESSION['allyCodes'])
    ? array_map('intval', array_keys($_SESSION['allyCodes']))
    : [];
$my_player_names = [];

// Check if a TB id and a round are given in URL, otherwise redirect to index
if (!isset($_GET['id'])) {
    error_log("No id: redirect to index.php");
    header("Location: index.php");
    exit();
}

$tw_id = isset($_GET['id']) && is_numeric($_GET['id']) ? (int) $_GET['id'] : 1;

// Get the associated TW data (define $tw)
include 'twvariables.php';

// define $isMyGuild, $isOfficer FROM $guild_id
list($isMyGuild, $isMyGuildConfirmed, $isBonusGuild, $isOfficer) = set_session_rights_for_guild($guild_id);

if (!empty($my_ally_codes)) {
    $placeholders = implode(',', array_fill(0, count($my_ally_codes), '?'));
    $stmt = $conn_guionbot->prepare(
        "SELECT name FROM players WHERE guildId = ? AND allyCode IN (".$placeholders.")"
    );
    $stmt->execute(array_merge([$guild_id], $my_ally_codes));
    $my_player_names = array_column($stmt->fetchAll(PDO::FETCH_ASSOC), 'name');
}
$my_player_names_lower = array_map('mb_strtolower', $my_player_names);

include 'portrait.php';

// read character dictionary
$dict_units_string = file_get_contents("../DATA/unitsList_dict.json");
$dict_units = json_decode($dict_units_string, true);
foreach ($dict_units as $def_id => $unit) {
    $dict_units_light[$def_id] = [];
    $dict_units_light[$def_id]['name'] = $dict_units[$def_id]['name'];
    $dict_units_light[$def_id]['forceAlignment'] = $dict_units[$def_id]['forceAlignment'];
    $dict_units_light[$def_id]['combatType'] = $dict_units[$def_id]['combatType'];
}
$dict_units = $dict_units_light;

$datacron_icons = load_datacron_icons($conn_guionbot);
$dict_categories = load_categories();
$dict_abilities_file = __DIR__ . '/../DATA/abilityList_dict.json';
$dict_abilities = json_decode(file_get_contents($dict_abilities_file), true) ?: [];

$FRE_FR = load_loc('FRE_FR');

// --------------- GET ZONE INFO FOR THE SQUADS -----------
// Prepare the SQL query
$query = "SELECT tw_squads.id AS squad_id,";
$query .= " tw_squads.side, tw_squads.zone_name, player_name, defId, cellIndex,";
$query .= " is_beaten, fights, gp, tier AS gear, unitRelicTier AS relic,";
$query .= " zetaCount, omicronCount,";
$query .= " datacrons.id AS datacron_id, datacrons.setId AS datacron_setId,";
$query .= " datacrons.focused AS datacron_focused,";
$query .= " datacrons.level_3 AS datacron_level_3, datacrons.level_6 AS datacron_level_6,";
$query .= " datacrons.level_9 AS datacron_level_9, datacrons.level_12 AS datacron_level_12,";
$query .= " datacrons.level_15 AS datacron_level_15";
$query .= " FROM tw_squads";
$query .= " JOIN tw_squad_cells ON tw_squad_cells.squad_id=tw_squads.id";
$query .= " JOIN tw_zones ON tw_zones.tw_id=tw_squads.tw_id AND tw_zones.side=tw_squads.side AND tw_zones.zone_name=tw_squads.zone_name";
$query .= " LEFT JOIN datacrons ON datacrons.id=tw_squads.datacron_id";
$query .= " WHERE tw_squads.tw_id=".$tw_id;
$query .= " AND (tw_zones.side='home' OR zoneState='ZONEOPEN'";
$query .= " OR (".(int) ($tw['currentRound'] ?? 0)." > 1 AND zoneState='ZONECOMPLETE'))";
$query .= " ORDER BY is_beaten, fights DESC, player_name, cellIndex";
//error_log("query = ".$query);
if ($isMyGuildConfirmed|$isBonusGuild|$isAdmin) {
    try {
        // Prepare the SQL query to fetch the zone information
        $stmt = $conn_guionbot->prepare($query);
        $stmt->execute();

        // Fetch all the results as an associative array
        $squad_list = $stmt->fetchAll(PDO::FETCH_ASSOC);

    } catch (PDOException $e) {
        error_log("Error fetching zone data: " . $e->getMessage());
        echo "Error fetching zone data: " . $e->getMessage();
    }
} else {
    $squad_list = [];
}

// reorganize by side then zone then team
$squads = [];
foreach($squad_list as $squad_element) {
    $side = $squad_element['side'];
    if (!isset($squads[$side])) {
        $squads[$side] = [];
    }
    $zone_name = $squad_element['zone_name'];
    if (!isset($squads[$side][$zone_name])) {
        $squads[$side][$zone_name] = [];
    }
    $squad_id = $squad_element['squad_id'];
    if (!isset($squads[$side][$zone_name][$squad_id])) {
        $squads[$side][$zone_name][$squad_id] = [
            "is_beaten" => $squad_element['is_beaten'],
            "fights" => $squad_element['fights'],
            "gp" => $squad_element['gp'],
            "datacron" => !empty($squad_element['datacron_id']) ? [
                "id" => $squad_element['datacron_id'],
                "setId" => $squad_element['datacron_setId'],
                "focused" => $squad_element['datacron_focused'],
                "level_3" => $squad_element['datacron_level_3'],
                "level_6" => $squad_element['datacron_level_6'],
                "level_9" => $squad_element['datacron_level_9'],
                "level_12" => $squad_element['datacron_level_12'],
                "level_15" => $squad_element['datacron_level_15']
            ] : null,
            "cells" => []
        ];
    }
    $cellIndex = $squad_element['cellIndex'];
    $squads[$side][$zone_name][$squad_id]["cells"][$cellIndex] = $squad_element;
}

// --------------- GET ZONE INFO FOR THE EVENTS -----------
// Prepare the SQL query
$query = "SELECT timestamp, event_type, zone_id,";
$query .= " players_author.name AS name, players_author.guildId AS guild_id,";
$query .= " players_squad.name AS squad_player_name,";
$query .= " squad_leader, squad_size, squad_dead, squad_tm";
$query .= " FROM tw_events";
$query .= " LEFT JOIN players AS players_author ON players_author.playerId=tw_events.author_id";
$query .= " LEFT JOIN players AS players_squad ON players_squad.playerId=tw_events.squad_player_id";
$query .= " WHERE tw_id=".$tw_id;
$query .= " AND event_type LIKE 'SQUAD%'";
$query .= " ORDER BY timestamp DESC";
//error_log("query = ".$query);
if ($isMyGuildConfirmed|$isBonusGuild|$isAdmin) {
    try {
        // Prepare the SQL query to fetch the zone information
        $stmt = $conn_guionbot->prepare($query);
        $stmt->execute();

        // Fetch all the results as an associative array
        $event_list = $stmt->fetchAll(PDO::FETCH_ASSOC);

    } catch (PDOException $e) {
        error_log("Error fetching event data: " . $e->getMessage());
        echo "Error fetching event data: " . $e->getMessage();
    }
} else {
    $event_list = [];
}

// reorganize by side then zone then timestamp
$events = [];
$zone_names = [];
$zone_names['tw_jakku01_phase01_conflict01'] = 'T1';
$zone_names['tw_jakku01_phase01_conflict02'] = 'B1';
$zone_names['tw_jakku01_phase02_conflict01'] = 'T2';
$zone_names['tw_jakku01_phase02_conflict02'] = 'B2';
$zone_names['tw_jakku01_phase03_conflict01'] = 'F1';
$zone_names['tw_jakku01_phase03_conflict02'] = 'T3';
$zone_names['tw_jakku01_phase03_conflict03'] = 'B3';
$zone_names['tw_jakku01_phase04_conflict01'] = 'F2';
$zone_names['tw_jakku01_phase04_conflict02'] = 'T4';
$zone_names['tw_jakku01_phase04_conflict03'] = 'B4';

foreach($event_list as $event_element) {
    $side = ($event_element['guild_id']==$guild_id?'away':'home');
    if (!isset($events[$side])) {
        $events[$side] = [];
    }
    $zone_name = $zone_names[$event_element['zone_id']];
    if (!isset($events[$side][$zone_name])) {
        $events[$side][$zone_name] = [];
    }
    $events[$side][$zone_name][] = $event_element;
}

function is_my_player($player_name) {
    global $my_player_names_lower;
    return in_array(mb_strtolower($player_name), $my_player_names_lower, true);
}

function event_table($events, $zone_name, $zone_side) {
    if (isset($events[$zone_side][$zone_name])) {
        $zone_events = $events[$zone_side][$zone_name];
        $filter_id = "event-filter-".$zone_side."-".$zone_name;
        echo "<input type='search' class='tw-filter' id='".$filter_id."' placeholder='Filter events...' autocomplete='off'>";
        echo "<table class='tw-event-table'>
";
        foreach($zone_events as $event) {
            $event_is_mine = is_my_player($event['name']);
            echo "<tr class='".($event_is_mine ? "tw-my-result" : "")."'>";
            $ts_hour = explode(' ', $event['timestamp'])[1];
            $ts_hour_int = explode('.', $ts_hour)[0];
            echo "<td>".$ts_hour_int."</td>";
            echo "<td>";
            if ($event['event_type']=='SQUADLOCKED') {
                echo "&#128073;".$event['name']." starts fight vs ".explode(':', $event['squad_leader'])[0]."@".$event['squad_player_name'];
            } else if ($event['event_type']=='SQUADAVAILABLE') {
                if ($event['squad_leader']==null) {
                    echo "&#10060;".$event['name']." cancels the fight";
                } else {
                    if ($event['squad_dead']==0 && $event['squad_tm']==1) {
                        echo "&#128165;"; // collision
                    } else {
                        echo "&#10060;"; // red cross
                    }
                    echo $event['name']." loses the fight vs ".explode(':', $event['squad_leader'])[0]."@".$event['squad_player_name']." (".($event['squad_size']-$event['squad_dead'])." remaining)";
                    if ($event['squad_dead']==0 && $event['squad_tm']==1) {
                        echo " >>> TM!";
                    }
                }
            } else if ($event['event_type']=='SQUADDEFEATED') {
                echo "&#9989;".$event['name']." wins vs ".explode(':', $event['squad_leader'])[0]."@".$event['squad_player_name'];
            }
            echo "</td>";
            echo "</tr>
";
        }
        echo "</table>
";
    } else {
        echo "No log yet... waiting for some action";
    }
}

$rarity_values = [];
$rarity_values['ONE_STAR'] = 1;
$rarity_values['TWO_STAR'] = 2;
$rarity_values['THREE_STAR'] = 3;
$rarity_values['FOUR_STAR'] = 4;
$rarity_values['FIVE_STAR'] = 5;
$rarity_values['SIX_STAR'] = 6;
$rarity_values['SEVEN_STAR'] = 7;

function squad_table($squads, $zones, $zone_name, $zone_side) {
    global $rarity_values;
    global $dict_units;
    global $datacron_icons;
    global $dict_categories;
    global $dict_abilities; 
    global $FRE_FR;

    if (isset($squads[$zone_side][$zone_name])) {
        $zone_squads = $squads[$zone_side][$zone_name];
        $filter_id = "team-filter-".$zone_side."-".$zone_name;
        echo $zones[$zone_side][$zone_name]['commandMsg']."</br>
";
        echo "<input type='search' class='tw-filter' id='".$filter_id."' placeholder='Filter by player or unit...' autocomplete='off'>";
        echo "<table>
";
        foreach($zone_squads as $squad_id => $squad) {
            $player_name = "";
            $unit_names = [];
            foreach ($squad["cells"] as $cell) {
                if ($player_name === "") {
                    $player_name = $cell['player_name'];
                }
                $unit_short_id = explode(':', $cell['defId'])[0];
                $unit_names[] = $dict_units[$unit_short_id]['name'] ?? $unit_short_id;
            }
            $team_is_mine = is_my_player($player_name);
            echo "<tr class='tw-team-row".($team_is_mine ? " tw-my-result" : "")."' data-player='".htmlspecialchars($player_name, ENT_QUOTES, 'UTF-8')."' data-units='".htmlspecialchars(implode(' ', $unit_names), ENT_QUOTES, 'UTF-8')."'>";
            $display_player = true;
            foreach($squad["cells"] as $cellIndex => $unit) {
                if ($display_player) {
                    echo "<td><b>".$unit['player_name']."</b><br/>".$squad["gp"]." (".$squad["fights"].")</td>";
                    $display_player = false;
                }

                // define unit characteristics
                $unit_short_id = explode(':', $unit['defId'])[0];
                $unit_rarity = $rarity_values[explode(':', $unit['defId'])[1]];
                $unit_alignment = $dict_units[$unit_short_id]['forceAlignment'];
                $unit_isShip = (int) ($dict_units[$unit_short_id]['combatType'] ?? 1) === 2;
                if ($dict_units[$unit_short_id]['combatType'] == 2 ) {
                    // ship
                    $unit_gear = 0;
                } else {
                    // not ship
                    $unit_gear = $unit['gear'];
                }
                echo "<td style='font-size:12".($squad['is_beaten']?";opacity:0.5":"")."'>";
                display_portrait(
                    $unit_short_id, 
                    $unit_alignment, 
                    $unit_rarity, 
                    $unit_gear, 
                    $unit['relic'], 
                    $unit['zetaCount'], 
                    $unit['omicronCount'],
                    $unit_isShip,
                    $unit_isShip && (int) $cellIndex >= 4
                );
                echo "</td>";
            }
            if (!empty($squad["datacron"])) {
                echo "<td style='font-size:12" . ($squad['is_beaten'] ? ";opacity:0.5" : "") . "'>";
                display_datacron($squad["datacron"], $datacron_icons, $dict_categories, $dict_abilities, $FRE_FR, true);
                echo "</td>";
            }
            echo "</tr>
";
        }
        echo "</table>
";
    } else {
        echo "Zone not yet open, you cannot see inside";
    }
}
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
    <link rel="stylesheet" href="https://fonts.googleapis.com/icon?family=Material+Icons">
    <link rel="stylesheet" href="portrait.css">
<style>
.tw-filter {
    display: block;
    width: 100%;
    max-width: 32rem;
    box-sizing: border-box;
    margin: 0.5rem 0;
    padding: 0.55rem 0.7rem;
    border: 1px solid #ccc;
    border-radius: 4px;
}

.tw-zone-tabs {
    display: inline-flex;
    width: 100%;
    border-bottom: 1px solid #ccc;
}

.tw-zone-tab {
    flex: 0 0 auto;
    padding: 0.75rem 1rem;
    border: 1px solid #ccc;
    border-bottom: none;
    background: #fff;
    cursor: pointer;
    font-size: 0.95rem;
}

.tw-zone-tab + .tw-zone-tab {
    border-left: none;
}

.tw-zone-tab.active {
    background: #e0e0e0;
    font-weight: 600;
}

.tw-zone-panel {
    display: none;
    padding: 0.5rem 0;
}

.tw-zone-panel.active {
    display: block;
    background-color: #fff;
}

.tw-zone-content,
.tw-zone-content .tw-zone-panel,
.tw-zone-content .tw-team-scroll {
    background-color: #fff;
}

.tw-team-scroll {
    width: 100%;
    max-width: 100%;
    overflow-x: auto;
    overflow-y: visible;
    -webkit-overflow-scrolling: touch;
}

.tw-team-scroll > table {
    width: max-content;
    min-width: max-content;
}

.tw-team-row.tw-filter-hidden,
.tw-event-table tr.tw-filter-hidden {
    display: none;
}

.tw-team-table {
    width: max-content !important;
    border-collapse: separate;
    border-spacing: 0;
}

.tw-team-table td {
    padding-left: 1rem;
    padding-right: 1rem;
}

.tw-team-scroll {
    overflow-x: auto;
    overflow-y: visible;
    -webkit-overflow-scrolling: touch;
}

.tw-team-scroll > table {
    width: max-content;
    min-width: max-content;
}

.tw-event-table {
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
}

.tw-event-table td {
    padding: 0.4rem 0.6rem;
    vertical-align: top;
    white-space: normal;
    overflow-wrap: anywhere;
}

.tw-event-table td:first-child {
    width: 4.5rem;
    white-space: nowrap;
}

.tw-team-table td:not(:first-child) {
    padding-left: 1rem;
    padding-right: 1rem;
}

.tw-my-result {
    background-color: lightgray !important;
}

/* Style the tab */
.tab {
  overflow: hidden;
  border: 1px solid #ccc;
  background-color: #f1f1f1;
}

/* Style the buttons that are used to open the tab content */
.tab button {
  background-color: inherit;
  float: left;
  border: none;
  outline: none;
  cursor: pointer;
  padding: 14px 16px;
  transition: 0.3s;
}

/* Change background color of buttons on hover */
.tab button:hover {
  background-color: #ddd;
}

/* Create an active/current tablink class */
.tab button.active {
  background-color: #ccc;
}

/* Style the tab content */
.tabcontent {
  display: none;
  padding: 6px 12px;
  border: 1px solid #ccc;
  border-top: none;
}

/* style for the collapsibles */
.collapsible {
  background-color: #777;
  color: white;
  cursor: pointer;
  padding: 18px;
  width: 100%;
  border: none;
  text-align: left;
  outline: none;
  font-size: 15px;
}

.active, .collapsible:hover {
  background-color: #555;
}

.collapsiblecontent {
  padding: 0 18px;
  display: none;
  overflow: hidden;
  background-color: #fff;
/* end of collapsible */

@media (max-width: 600px) {
    .container {
        width: 100%;
        max-width: 100%;
    }

    .card {
        width: 100%;
        box-sizing: border-box;
    }

    .collapsible {
        padding: 0.8rem;
        font-size: 0.95rem;
    }

    .collapsiblecontent {
        padding: 0.4rem;
    }

    .tw-team-scroll {
        width: 100%;
        max-width: 100%;
        overflow-x: auto;
    }

    .tw-team-table {
        width: max-content !important;
    }

    .tw-team-table td {
        padding-left: 0.6rem;
        padding-right: 0.6rem;
    }

    .tw-event-table {
        width: 100%;
        table-layout: fixed;
    }

    .tw-event-table td {
        padding: 0.45rem 0.35rem;
        font-size: 0.9rem;
        line-height: 1.3;
        white-space: normal;
        overflow-wrap: anywhere;
        word-break: break-word;
    }

    .tw-event-table td:first-child {
        width: 3.8rem;
        font-size: 0.8rem;
    }
}

</style>

</head>
<body>
<div class="site-container">
<div class="site-pusher">

    <!-- Navigation Bar -->
    <?php include 'navbar.php' ; ?>

    <div class="site-content">
    <div class="container">

    <?php include 'twheader.php' ; ?>

    <?php if ($isMyGuildConfirmed||$isBonusGuild||$isAdmin): ?>
    <div class="card">
        <div id="defaultmessage">
            Click on a zone to see the teams
        </div>
    <div class="row">
    <div class="col s12">
    <div class="col s12 teamside" style="display:none" id="hometeamside">
            <!-- HOME ZONES -->
            <!-- Zone content -->
            <?php
            //foreach($squads['home'] as $zone_name => $zone_squads) {
            foreach(['B1', 'B2', 'B3', 'B4', 'T1', 'T2', 'T3', 'T4', 'F1', 'F2'] as $zone_name) {
                echo "<div id='h".$zone_name."' class='hometabcontent tw-zone-content'>";
                echo "<div class='tw-zone-tabs'>";
                echo "<button type='button' class='tw-zone-tab active' data-tab='teams'>Home ".$zone_name." teams</button>";
                echo "<button type='button' class='tw-zone-tab' data-tab='events'>Home ".$zone_name." events</button>";
                echo "</div>";
                echo "<div class='tw-zone-panel active' data-panel='teams'><div class='tw-team-scroll'>";
                squad_table($squads, $zones, $zone_name, 'home');
                echo "</div></div>";
                echo "<div class='tw-zone-panel' data-panel='events'>";
                event_table($events, $zone_name, 'home');
                echo "</div>";
                echo "</div>";
            }
            ?>
    </div> <!-- class="col s12" -->

    <div class="col s12 teamside" style="display:none" id="awayteamside">
            <!-- AWAY ZONES -->
            <?php
            foreach(['B1', 'B2', 'B3', 'B4', 'T1', 'T2', 'T3', 'T4', 'F1', 'F2'] as $zone_name) {
                echo "<div id='a".$zone_name."' class='awaytabcontent tw-zone-content'>";
                echo "<div class='tw-zone-tabs'>";
                echo "<button type='button' class='tw-zone-tab active' data-tab='teams'>Away ".$zone_name." teams</button>";
                echo "<button type='button' class='tw-zone-tab' data-tab='events'>Away ".$zone_name." events</button>";
                echo "</div>";
                echo "<div class='tw-zone-panel active' data-panel='teams'><div class='tw-team-scroll'>";
                squad_table($squads, $zones, $zone_name, 'away');
                echo "</div></div>";
                echo "<div class='tw-zone-panel' data-panel='events'>";
                event_table($events, $zone_name, 'away');
                echo "</div>";
                echo "</div>";

            }
            ?>

        </div>
        </div>
        </div>
        </div>
    <?php else: ?>
        You are not allowed to see zone contents for this guild
    <?php endif; //($isMyGuildConfirmed||$isBonusGuild||$isAdmin) ?>

    </div> <!-- container -->
    </div> <!-- site-content -->
    <div class="site-cache" id="site-cache" onclick="document.body.classList.toggle('with--sidebar')"></div>

</div>
</div>

<script>
document.addEventListener("DOMContentLoaded", function() {
    document.querySelectorAll(".tw-zone-content").forEach(function(zone) {
        zone.querySelectorAll(".tw-zone-tab").forEach(function(tab) {
            tab.addEventListener("click", function() {
                zone.querySelectorAll(".tw-zone-tab").forEach(function(item) {
                    item.classList.toggle("active", item === tab);
                });
                zone.querySelectorAll(".tw-zone-panel").forEach(function(panel) {
                    panel.classList.toggle("active", panel.dataset.panel === tab.dataset.tab);
                });
            });
        });
    });

    document.querySelectorAll(".tw-filter").forEach(function(input) {
        input.addEventListener("input", function() {
            var filter = this.value.trim().toLocaleLowerCase();
            var panel = this.closest(".tw-zone-panel");

            if (this.id.indexOf("team-filter-") === 0) {
                panel.querySelectorAll(".tw-team-row").forEach(function(row) {
                    var player = (row.dataset.player || "").toLocaleLowerCase();
                    var units = (row.dataset.units || "").toLocaleLowerCase();
                    row.classList.toggle(
                        "tw-filter-hidden",
                        filter !== "" && !player.includes(filter) && !units.includes(filter)
                    );
                });
            } else {
                panel.querySelectorAll(".tw-event-table tr").forEach(function(row) {
                    row.classList.toggle(
                        "tw-filter-hidden",
                        filter !== "" && !row.textContent.toLocaleLowerCase().includes(filter)
                    );
                });
            }
        });
    });
});
</script>
<script>
function openZone(evt, zoneSide, zoneName) {
  // Declare all variables
  var i, tabcontent, tablinks;

  // Get the default message "click a zone" and hide it
  document.getElementById("defaultmessage").style.display = "none";

  // Get all side elements with class="teamside" and hide them
  tabs = document.getElementsByClassName("teamside");
  for (i = 0; i < tabs.length; i++) {
    tabs[i].style.display = "none";
  }

  // Get all zone elements with class="tabcontent" and hide them
  tabcontent = document.getElementsByClassName(zoneSide+"tabcontent");
  for (i = 0; i < tabcontent.length; i++) {
    tabcontent[i].style.display = "none";
  }

  // Show the side tab, and add an "active" class to the button that opened the tab
  document.getElementById(zoneSide+"teamside").style.display = "block";

  // Show the current tab, and add an "active" class to the button that opened the tab
  document.getElementById(zoneName).style.display = "block";

  // Highlight the selected zone on the map.
  document.querySelectorAll(".tw-map-svg g.tw-zone-selected").forEach(function(zone) {
    zone.classList.remove("tw-zone-selected");
  });
  document.querySelectorAll(
    '.tw-map-svg g[data-side="' + zoneSide + '"][data-zone="' + zoneName.substring(1) + '"]'
  ).forEach(function(zone) {
    zone.classList.add("tw-zone-selected");
  });
}
</script>
</body>

<script>
/* event listener for all collapsible buttons */
var coll = document.getElementsByClassName("collapsible");
var i;

for (i = 0; i < coll.length; i++) {
  coll[i].addEventListener("click", function() {
    this.classList.toggle("active");
    var content = this.nextElementSibling;
    if (content.style.display === "block") {
      content.style.display = "none";
    } else {
      content.style.display = "block";
    }
  });
}
/* end of collapsible buttons */
</script>
</html>
