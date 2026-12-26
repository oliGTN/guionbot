<?php

function display_tb_header($guild_id, $guild_name, $tb, $round, $zones, $isMyGuild, $isMyGuildConfirmed, $isOfficer, $isBonusGuild, $isAdmin) {
    $tb_id = $tb['tb_id'];
    $tb_full_id = $tb['tb_full_id'];
    $round_stars = get_tb_round_stars($tb_id, $round);
?>
    <h2 style="display:inline"><a href='/tbs.php?gid=<?php echo $guild_id; ?>'>TB</a> for <a href='/g.php?gid=<?php echo $guild_id; ?>'><?php echo $guild_name; ?></a></h2> - <?php echo $tb['tb_name'];?>
    <div><?php echo "last update on ".$tb['lastUpdated']; ?></div>

    <div class="card">
        <p style="color:green;display:inline"><?php echo ($isMyGuild ? 'You are '.($isOfficer ? 'an officer ' : '').'in this guild' : ''); ?><small><?php echo ($isMyGuild && !$isMyGuildConfirmed ? ' (to confirm your identity and access restricted guild data, please run <i>go.register &lt;allyCode&gt; confirm</i> in a Direct Message to <a href="https://discordapp.com/users/752969647233564703/">the bot</a>)':''); ?></small>
        </p>

        <p style="color:green;display:inline"><?php echo ($isBonusGuild ? 'You are a guest in this guild' : ''); ?></p>
        <p style="color:red;display:inline"><br/><?php echo ($isAdmin ? 'You are logged as an administrator' : ''); ?></p>
    </div>

<!-- Clickable round numbers for large screens -->
<div class="phases hide-on-small-and-down">
    <?php for($i = 1; $i <= $tb['max_round']; $i++) {
        echo "<a href='tb.php?id=".$tb_id."&round=".$i."' ".($i==$round?"class='active'":'').">".($i==$tb['current_round']?"&#11093;":'')."Round ".$i."</a>";
        if ($i < $tb['max_round']) {
            echo "&gt;";
        }
    }

    $string = file_get_contents("../DATA/tb_definition.json");
    $dict_tb = json_decode($string, true);
?>
</div>
<!-- style for clickable rounds -->
<style type="text/css">
    /* Keep the zone cards aligned even when a zone title wraps. */
    .platoon-cell {
        width: 50%;
        white-space: nowrap;
        overflow: hidden;
    }

    .zone-heading {
        min-height: 4.5em;
        display: flex;
        align-items: flex-start;
    }

    .zone-heading h4 {
        margin: 0.5rem 0;
    }

    .platoon-command-line {
        display: flex;
        align-items: baseline;
        flex-wrap: wrap;
        gap: 6px;
        margin: 4px 0 8px;
    }

    .platoon-command-line p {
        display: inline;
        margin: 0;
        overflow-wrap: anywhere;
    }

    .tb-platoon-edit {
        padding: 2px 7px;
        font-size: 0.85em;
        cursor: pointer;
        white-space: nowrap;
    }

    .tb-platoon-forbidden-mark {
        color: #b71c1c;
    }

    .tb-platoon-modal-backdrop {
        display: none;
        position: fixed;
        inset: 0;
        z-index: 10000;
        background: rgba(0, 0, 0, 0.55);
        align-items: center;
        justify-content: center;
        padding: 16px;
    }

    .tb-platoon-modal-backdrop.is-open {
        display: flex;
    }

    .tb-platoon-modal {
        width: min(460px, 100%);
        background: white;
        color: #222;
        border-radius: 6px;
        padding: 20px;
        box-shadow: 0 8px 30px rgba(0, 0, 0, 0.3);
    }

    .tb-platoon-modal-header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        margin-bottom: 12px;
    }

    .tb-platoon-modal-header h5 {
        margin: 0;
    }

    .tb-platoon-modal-close {
        border: 0;
        background: transparent;
        font-size: 24px;
        cursor: pointer;
    }

    .tb-platoon-modal input {
        box-sizing: border-box;
        width: 100%;
        margin: 8px 0 14px;
        padding: 10px;
    }

    .tb-platoon-modal-actions {
        display: flex;
        gap: 10px;
    }

    .tb-platoon-modal-actions button {
        flex: 1;
        padding: 9px 12px;
        cursor: pointer;
    }

    .tb-platoon-modal-actions button.is-current-order {
        background: #5b7fbd;
        color: #fff;
        border: 2px solid #294d87;
        font-weight: bold;
        box-shadow: 0 0 0 2px rgba(41, 77, 135, 0.2);
    }

    .tb-zone-edit {
        font-size: 0.75em;
        margin-left: 8px;
    }

    @media only screen and (max-width: 600px) {
        .zone-heading {
            min-height: 0;
        }
    }

    .phases {
        font-size: 18px;
        margin: 20px 0 20px;
    }

    .phases a {
        padding: 0 2px 2px;
    }

    .phases a.active {
        color: #333;
        font-weight: bold;
        cursor: default;
        border-bottom: 4px solid #9A6CFF;
    }

    .phases i.fas.fa-chevron-right {
        color: rgba(0, 0, 0, .3);
        font-size: 14px;
        margin: 0 3px;
        vertical-align: middle;
    }
</style>

<!-- Dropdown round menu for small screens -->
<div class="hide-on-med-and-up">
    <div class="dropdown">
        <form>
        <select style="width:200px" name="list" id="list" accesskey="target" onchange="phaseClicked()">
            <?php for($i = 1; $i <= $tb['max_round']; $i++) {
                echo "<option value='".$i."' ".($i==$round?"selected='selected'":'').">".($i==$tb['current_round']?"&#11093;":'')."Round ".$i."</option>\n";
            }?>
        </select>
        </form>
    </div>
    <script>
        function phaseClicked(){
            let userPicked = document.getElementById("list").value;
            new_url ="tb.php?id=<?php echo $tb_id; ?>&round="+userPicked;
            console.log(new_url);
            window.location.href=new_url;
        }
    </script>
<br/><br/>
</div>

<div class="card">
Score for this round:
<div style="display:inline" id="total-stars"><?php echo $round_stars; ?>&#11088;</div>
</div>

    <!-- Cards for zones -->
<div id="resume" class="active">
    <div class="row">
        <?php
        // Loop through each tb and display in a table row
        if (!empty($zones)) {
            foreach ($zones as $zone) {
                $zone_id = $zone['zone_id'];
                $score = $zone['score'];
                $estimated_platoons = $zone['estimated_platoons'];
                $estimated_strikes = $zone['estimated_strikes'];
                $estimated_deployments = $zone['estimated_deployments'];
                $score_step1 = $zone['score_step1'];
                $score_step2 = $zone['score_step2'];
                $score_step3 = $zone['score_step3'];

                //manage symbols for bonus zones
                $empty_star = "&#x2605;";
                $full_star = "&#11088;";
                $empty_circle = "&#x25CF;";
                $full_circle = "&#x1F535;";
                if (substr($zone['zone_name'], -1)=='b') {
                    $empty_star_12 = $empty_circle;
                    $star_12 = $full_circle;
                } else {
                    $empty_star_12 = $empty_star;
                    $star_12 = $full_star;
                }

                // prepare display variables
                if ($score >= $score_step3) {
                    $step_count = 3;
                    $star_txt = "$star_12$star_12$full_star";
                    $next_step_score = $score_step3;
                } elseif ($score >= $score_step2) {
                    $step_count = 2;
                    $star_txt = "$star_12$star_12$empty_star";
                    $next_step_score = $score_step3;
                } elseif ($score >= $score_step1) {
                    $step_count = 1;
                    $star_txt = "$star_12$empty_star_12$empty_star";
                    $next_step_score = $score_step2;
                } else {
                    $step_count = 0;
                    $star_txt = "$empty_star_12$empty_star_12$empty_star";
                    $next_step_score = $score_step1;
                }

                // prepare graph inputs
                $x_step1 = $score_step1 / $score_step3 * 100;
                $x_step2 = $score_step2 / $score_step3 * 100;
                $x_score = min(100, $score / $score_step3 * 100);
                $x_platoons = min(100, $x_score + $estimated_platoons / $score_step3 * 100);
                $x_strikes = min(100, $x_platoons + $estimated_strikes / $score_step3 * 100);
                $x_deployments = min(100, $x_strikes + $estimated_deployments / $score_step3 * 100);
                ?>

                <div class="col s12 m12 l4">
                    <div class="zone-heading">
                        <h4><?php
                            $isZoneForbidden = isset($zone['cmdCmd']) && (int) $zone['cmdCmd'] === 3;
                            if ($isZoneForbidden) {
                                echo '<span class="tb-forbidden-mark">&#x1F6AB; </span>';
                            }
                            echo htmlspecialchars($zone['zone_name'], ENT_QUOTES, 'UTF-8')
                                .' - <small>'.htmlspecialchars($dict_tb[$zone_id]['fullname'], ENT_QUOTES, 'UTF-8').'</small>';
                            if (($isMyGuildConfirmed && $isOfficer) || $isAdmin) {
                                echo ' <button type="button" class="tb-platoon-edit tb-zone-edit"'
                                    .' data-order-type="zone"'
                                    .' data-zone-id="'.htmlspecialchars((string) $zone_id, ENT_QUOTES, 'UTF-8').'"'
                                    .' data-zone-msg="'.htmlspecialchars((string) ($zone['cmdMsg'] ?? ''), ENT_QUOTES, 'UTF-8').'"'
                                    .' data-current-command="'.htmlspecialchars((string) ($zone['cmdCmd'] ?? '1'), ENT_QUOTES, 'UTF-8').'"'
                                    .' onclick="openTbPlatoonEditor(this)">set orders</button>';
                            }
                        ?></h4>
                    </div>
                    <div class="platoon-command-line">
                        <b>Zone</b>
                        <p class="zone-command-message"><?php echo htmlspecialchars((string) ($zone['cmdMsg'] ?? ''), ENT_QUOTES, 'UTF-8'); ?></p>
                    </div>
                    <div class="card zone">
                        <div class="card-content">
                            <div class="stars">
                                <?php echo $star_txt; ?>
                            </div>
                            <div class="score-text">
                                <?php echo number_format($score, 0, ".", " ");?> /<small><?php echo number_format($next_step_score, 0, ".", " ");?></small>
                            </div>
                            <svg width="100%" height="70">
                                <!-- frame -->
                                <rect width="100%" height="30" style="fill:gainsboro;stroke:none;"></rect>

                                <!-- green score -->
                                <rect width="<?php echo $x_score;?>%" height="30" style="fill:green;">
                                    <title>Current score: <?php echo number_format($score, 0, ".", " ");?></title>
                                </rect>

                                <!-- light green platons -->
                                <rect id="platoons-<?php echo $zone['zone_name'];?>" data-zone-id="<?php echo htmlspecialchars((string)$zone_id, ENT_QUOTES, 'UTF-8'); ?>" x="<?php echo $x_score;?>%" width="<?php echo $x_platoons-$x_score;?>%" height="30" style="fill:lightgreen;">
                                    <title>Estimated platoons: <?php echo number_format($estimated_platoons, 0, ".", " ");?></title>
                                </rect>

                                <!-- orange strikes -->
                                <rect id="fights-<?php echo $zone['zone_name'];?>" data-zone-id="<?php echo htmlspecialchars((string)$zone_id, ENT_QUOTES, 'UTF-8'); ?>" x="<?php echo $x_platoons;?>%" width="<?php echo $x_strikes-$x_platoons;?>%" height="30" style="fill:orange;">
                                    <title>Estimated strikes: <?php echo number_format($estimated_strikes, 0, ".", " ");?></title>
                                </rect>

                                <!-- yellow deployments -->
                                <rect id="deploy-<?php echo $zone['zone_name'];?>" data-zone-id="<?php echo htmlspecialchars((string)$zone_id, ENT_QUOTES, 'UTF-8'); ?>" x="<?php echo $x_strikes;?>%" width="<?php echo $x_deployments-$x_strikes;?>%" height="30" style="fill:yellow;">
                                    <title>Deployments: <?php echo number_format($estimated_strikes, 0, ".", " ");?></title>
                                </rect>
                                <rect width="100%" height="30" style="fill:none;stroke:black;"></rect>
                                <line x1="<?php echo $x_step1?>%" y1="0" x2="<?php echo $x_step1;?>%" y2="30" style="stroke:gray"></line>
                                <line x1="<?php echo $x_step2?>%" y1="0" x2="<?php echo $x_step2;?>%" y2="30" style="stroke:gray"></line>
                                <line x1="<?php echo $x_score?>%" y1="0" x2="<?php echo $x_score;?>%" y2="50" style="stroke:darkgreen;stroke-width:2"></line>
                                <text x="0%" y="40" font-size="10">0</text>
                                <text x="<?php echo $x_step1;?>%" y="40" text-anchor="end" font-size="10"><?php echo number_format($score_step1, 0, ".", " ");?></text>
                                <text x="<?php echo $x_step2;?>%" y="40" text-anchor="end" font-size="10"><?php echo number_format($score_step2, 0, ".", " ");?></text>
                                <text x="100%" y="40" text-anchor="end" font-size="10"><?php echo number_format($score_step3, 0, ".", " ");?></text>
                                <text x="<?php echo $x_score;?>%" y="60" text-anchor="<?php echo ($score<$score_step3/2?'':"end");?>" font-size="12">&nbsp;<?php echo number_format($score, 0, ".", " ");?>&nbsp;</text>
                            </svg>
                            <div class="row">
                            <div class="col s12"><small>
                                <div class="platoon-command-line">
                                    <b>
                                        <?php if (isset($zone['recon_cmdCmd']) && (int) $zone['recon_cmdCmd'] === 3): ?>
                                            <span class="tb-platoon-forbidden-mark">&#x1F6AB; </span>
                                        <?php endif; ?>
                                        Platoons
                                    </b>
                                    <p class="from-game-status"><?php echo htmlspecialchars((string) ($zone['recon_cmdMsg'] ?? ''), ENT_QUOTES, 'UTF-8'); ?></p>
                                    <?php if ($isMyGuildConfirmed && $isOfficer): ?>
                                        <button type="button"
                                                class="tb-platoon-edit"
                                                data-order-type="platoon"
                                                data-zone-id="<?php echo htmlspecialchars((string) $zone_id, ENT_QUOTES, 'UTF-8'); ?>"
                                                data-zone-msg="<?php echo htmlspecialchars((string) ($zone['recon_cmdMsg'] ?? ''), ENT_QUOTES, 'UTF-8'); ?>"
                                                data-current-command="<?php echo htmlspecialchars((string) ($zone['recon_cmdCmd'] ?? '1'), ENT_QUOTES, 'UTF-8'); ?>"
                                                onclick="openTbPlatoonEditor(this)">set orders</button>
                                    <?php endif; ?>
                                </div>
                                <table style="table-layout:fixed;width:100%;">
                                    <tr>
                                        <td class="platoon-cell" data-zone-id="<?php echo htmlspecialchars((string)$zone_id, ENT_QUOTES, 'UTF-8'); ?>" data-platoon-score="<?php echo (int)($dict_tb[$zone_id]['platoonScore'] ?? 0); ?>" style="text-align:center;background-color:<?php echo ($zone['recon1_filled']==15?'lightgreen':'orange');?>"><?php echo $zone['recon1_filled'];?></td>
                                        <td class="platoon-cell" data-zone-id="<?php echo htmlspecialchars((string)$zone_id, ENT_QUOTES, 'UTF-8'); ?>" data-platoon-score="<?php echo (int)($dict_tb[$zone_id]['platoonScore'] ?? 0); ?>" style="text-align:center;background-color:<?php echo ($zone['recon4_filled']==15?'lightgreen':'orange');?>"><?php echo $zone['recon4_filled'];?></td>
                                    </tr>
                                    <tr>
                                        <td class="platoon-cell" data-zone-id="<?php echo htmlspecialchars((string)$zone_id, ENT_QUOTES, 'UTF-8'); ?>" data-platoon-score="<?php echo (int)($dict_tb[$zone_id]['platoonScore'] ?? 0); ?>" style="text-align:center;background-color:<?php echo ($zone['recon2_filled']==15?'lightgreen':'orange');?>"><?php echo $zone['recon2_filled'];?></td>
                                        <td class="platoon-cell" data-zone-id="<?php echo htmlspecialchars((string)$zone_id, ENT_QUOTES, 'UTF-8'); ?>" data-platoon-score="<?php echo (int)($dict_tb[$zone_id]['platoonScore'] ?? 0); ?>" style="text-align:center;background-color:<?php echo ($zone['recon5_filled']==15?'lightgreen':'orange');?>"><?php echo $zone['recon5_filled'];?></td>
                                    </tr>
                                    <tr>
                                        <td class="platoon-cell" data-zone-id="<?php echo htmlspecialchars((string)$zone_id, ENT_QUOTES, 'UTF-8'); ?>" data-platoon-score="<?php echo (int)($dict_tb[$zone_id]['platoonScore'] ?? 0); ?>" style="text-align:center;background-color:<?php echo ($zone['recon3_filled']==15?'lightgreen':'orange');?>"><?php echo $zone['recon3_filled'];?></td>
                                        <td class="platoon-cell" data-zone-id="<?php echo htmlspecialchars((string)$zone_id, ENT_QUOTES, 'UTF-8'); ?>" data-platoon-score="<?php echo (int)($dict_tb[$zone_id]['platoonScore'] ?? 0); ?>" style="text-align:center;background-color:<?php echo ($zone['recon6_filled']==15?'lightgreen':'orange');?>"><?php echo $zone['recon6_filled'];?></td>
                                    </tr>
                                </table></small>
                            </div>
                            </div>
                        </div>
                    </div>
                </div>
            <?php }
        }?>
    </div>
</div>

<div id="tb-platoon-modal-backdrop" class="tb-platoon-modal-backdrop"
     role="dialog" aria-modal="true" aria-labelledby="tb-platoon-modal-title"
     onclick="if (event.target === this) closeTbPlatoonEditor()">
    <div class="tb-platoon-modal">
        <div class="tb-platoon-modal-header">
            <h5 id="tb-platoon-modal-title">Set orders</h5>
            <button type="button" class="tb-platoon-modal-close"
                    aria-label="Close" onclick="closeTbPlatoonEditor()">&times;</button>
        </div>
        <input id="tb-platoon-command-message" type="text" maxlength="75"
               autocomplete="off" aria-label="Order message">
        <div class="tb-platoon-modal-actions">
            <button id="tb-platoon-forbid" data-command="3" type="button"
                    onclick="saveTbPlatoonCommand(3)">close</button>
            <button id="tb-platoon-no-order" data-command="1" type="button"
                    onclick="saveTbPlatoonCommand(1)">no order</button>
            <button id="tb-platoon-focus" data-command="2" type="button"
                    onclick="saveTbPlatoonCommand(2)">focus</button>
        </div>
    </div>
</div>

<script>
let tbPlatoonEditorButton = null;

function openTbPlatoonEditor(button) {
    tbPlatoonEditorButton = button;
    const isZoneOrder = button.dataset.orderType === 'zone';
    document.getElementById('tb-platoon-modal-title').textContent =
        isZoneOrder ? 'Set zone orders' : 'Set platoon orders';
    document.getElementById('tb-platoon-command-message').value = button.dataset.zoneMsg || '';
    const currentCommand = String(button.dataset.currentCommand || '1');
    document.querySelectorAll('.tb-platoon-modal-actions button').forEach(action => {
        action.classList.toggle('is-current-order', action.dataset.command === currentCommand);
        action.setAttribute('aria-pressed', action.dataset.command === currentCommand ? 'true' : 'false');
    });
    document.getElementById('tb-platoon-modal-backdrop').classList.add('is-open');
    document.getElementById('tb-platoon-command-message').focus();
}

function closeTbPlatoonEditor() {
    document.getElementById('tb-platoon-modal-backdrop').classList.remove('is-open');
    tbPlatoonEditorButton = null;
}

async function saveTbPlatoonCommand(command) {
    const button = tbPlatoonEditorButton;
    if (!button || button.disabled) {
        return;
    }

    const messageInput = document.getElementById('tb-platoon-command-message');
    const message = messageInput.value;
    const actions = document.querySelectorAll('.tb-platoon-modal-actions button');
    actions.forEach(action => action.disabled = true);

    try {
        const response = await fetch('/tbzmsg.php', {
            method: 'POST',
            headers: {
                'Accept': 'application/json',
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                guild_id: <?php echo json_encode((string) $guild_id); ?>,
                tb_id: <?php echo json_encode((string) $tb_full_id); ?>,
                list_orders: [{
                    zone_id: button.dataset.orderType === 'platoon'
                        ? button.dataset.zoneId + '_recon01'
                        : button.dataset.zoneId,
                    zone_msg: message,
                    zone_cmd: String(command)
                }]
            })
        });

        const data = await response.json();
        if (!response.ok || Number(data.err_code) !== 0) {
            throw new Error(data.err_txt || 'Unable to update order');
        }

        button.dataset.zoneMsg = message;
        button.dataset.currentCommand = String(command);
        if (button.dataset.orderType === 'platoon') {
            const zoneCard = button.closest('.zone');
            const messageElement = zoneCard ? zoneCard.querySelector('.from-game-status') : null;
            if (messageElement) messageElement.textContent = message;
            const platoonLabel = button.parentElement.querySelector('b');
            if (platoonLabel) {
                const existingMark = platoonLabel.querySelector('.tb-platoon-forbidden-mark');
                if (Number(command) === 3 && !existingMark) {
                    const mark = document.createElement('span');
                    mark.className = 'tb-platoon-forbidden-mark';
                    mark.textContent = '🚫 ';
                    platoonLabel.insertBefore(mark, platoonLabel.firstChild);
                } else if (Number(command) !== 3 && existingMark) existingMark.remove();
            }
        } else {
            const zoneCard = button.closest('.col');
            const zoneMessage = zoneCard ? zoneCard.querySelector('.zone-command-message') : null;
            if (zoneMessage) zoneMessage.textContent = message;

            const heading = button.closest('.zone-heading');
            const title = heading ? heading.querySelector('h4') : null;
            if (title) {
                const existingMark = title.querySelector('.tb-forbidden-mark');
                if (Number(command) === 3 && !existingMark) {
                    const mark = document.createElement('span');
                    mark.className = 'tb-forbidden-mark';
                    mark.textContent = '🚫 ';
                    title.insertBefore(mark, title.firstChild);
                } else if (Number(command) !== 3 && existingMark) existingMark.remove();
            }
        }
        closeTbPlatoonEditor();
    } catch (error) {
        window.alert('ERROR: ' + error.message);
    } finally {
        actions.forEach(action => action.disabled = false);
    }
}

document.addEventListener('keydown', function(event) {
    if (event.key === 'Escape') {
        closeTbPlatoonEditor();
    }
});

</script>

<?php
}
?>
