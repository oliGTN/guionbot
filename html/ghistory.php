<?php
require_once 'security.php';

ini_set('session.gc_maxlifetime', 3600 * 24 * 7);
session_set_cookie_params([
    'lifetime' => 3600 * 24 * 7,
    'path' => '/',
    'secure' => true,
    'httponly' => true,
    'samesite' => 'Lax',
]);
session_start();

require 'guionbotdb.php';
include 'gvariables.php';

$isAdmin = !empty($_SESSION['admin']);

if (!isset($_GET['gid'])) {
    header('Location: index.php');
    exit();
}

$guild_id = get_required_guild_id();

if (!isset($_SESSION['guild']) || ($_SESSION['guild']['id'] ?? null) !== $guild_id) {
    include 'gdata.php';
}

$guild = $_SESSION['guild'];
[$isMyGuild, $isMyGuildConfirmed, $isBonusGuild, $isOfficer] = set_session_rights_for_guild($guild_id);

// Ally codes linked to the currently connected Discord user.
$my_ally_codes = isset($_SESSION['allyCodes']) && is_array($_SESSION['allyCodes'])
    ? array_map('intval', array_keys($_SESSION['allyCodes']))
    : [];

try {
    $stmt = $conn_guionbot->prepare(
        "SELECT
            ge.timestamp,
            ge.description,
            p.name,
            p.allyCode
         FROM guild_evolutions AS ge
         JOIN players AS p
            ON p.playerId = ge.playerId
         WHERE ge.guild_id = :guild_id
         ORDER BY ge.timestamp DESC
         LIMIT 50"
    );
    $stmt->execute([':guild_id' => $guild_id]);
    $player_evolutions = $stmt->fetchAll(PDO::FETCH_ASSOC);
} catch (PDOException $e) {
    error_log('Error fetching guild player history: ' . $e->getMessage());
    $player_evolutions = [];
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
</head>
<body>
<div class="site-container">
    <div class="site-pusher">
        <?php include 'navbar.php'; ?>

        <div class="site-content">
            <div class="container">
                <?php include 'gheader.php'; ?>

                <h3>Latest player movements</h3>
                <div class="card">
                    <table>
                        <thead>
                            <tr>
                                <th>Date</th>
                                <th>Player</th>
                                <th>Description</th>
                            </tr>
                        </thead>
                        <tbody>
                        <?php
                        if (!empty($player_evolutions)) {
                            foreach ($player_evolutions as $evo) {
                                if ($evo['description'] === 'removed') {
                                    $evo_display = 'leaves the guild';
                                } elseif ($evo['description'] === 'added') {
                                    $evo_display = 'joins the guild';
                                } elseif (
                                    substr(
                                        (string) $evo['description'],
                                        0,
                                        strlen('guildMemberLevel changed')
                                    ) === 'guildMemberLevel changed'
                                ) {
                                    $last = substr((string) $evo['description'], -1);
                                    $evo_display = $last === '4'
                                        ? 'role changed to leader'
                                        : ($last === '3'
                                            ? 'role changed to officer'
                                            : 'role changed to member');
                                } else {
                                    $evo_display = $evo['description'];
                                }

                                $isMyPlayer = in_array((int) $evo['allyCode'], $my_ally_codes, true);
                                $line_color = $isMyPlayer ? 'lightgray' : '';

                                echo '<tr style="background-color:' . h($line_color) . '">';
                                echo '<td>' . h($evo['timestamp']) . '</td>';
                                echo "<td><a href='p.php?ac="
                                    . rawurlencode((string) $evo['allyCode'])
                                    . "'>"
                                    . h($evo['name'])
                                    . '</a></td>';
                                echo '<td>' . h($evo_display) . '</td>';
                                echo '</tr>';
                            }
                        } else {
                            echo '<tr><td colspan="3">No player history found.</td></tr>';
                        }
                        ?>
                        </tbody>
                    </table>
                </div>
            </div>
        </div>

        <div class="site-cache" id="site-cache"></div>
    </div>
</div>
</body>
<?php include 'sitefooter.php'; ?>
</html>
