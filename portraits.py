import requests
import os
import math
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import json
import io
from PIL import ImageOps

import golog
import data

font8 = ImageFont.truetype("IMAGES"+os.path.sep+"arial.ttf", 8)
font12 = ImageFont.truetype("IMAGES"+os.path.sep+"arial.ttf", 12)
font24 = ImageFont.truetype("IMAGES"+os.path.sep+"arial.ttf", 24)
courier24 = ImageFont.truetype("IMAGES"+os.path.sep+"courier.ttf", 24)

NAME_HEIGHT = 30
PORTRAIT_SIZE = 168
MAX_WIDTH_PORTRAITS = 10
LINE_SPACING=4

# list for guild logos, recovered from gamedata.json / 24 / 2
dict_colors = { "bright_orange_brown": ["0xFFCA52FF", "0x5C2C1AFF"],
                "bright_blue_dark_blue": ["0xA4DCFFFF", "0x0020BFFF"],
                "white_red": ["0xC0C0C0FF", "0x920000FF"],
                "cyan_purple": ["0x00D4FFFF", "0x880084FF"],
                "gold_purple": ["0xB88804FF", "0x542583FF"],
                "green_blue": ["0x05FF9CFF", "0x1A427DFF"],
                "red_white": ["0xEB2429FF", "0xEAE4D6FF"],
                "green_dark_green": ["0xC6FA08FF", "0x283E04FF"]
              }
reverse_guild_logos = ['guild_icon_senate', 
                       'guild_icon_flame',
                       'guild_icon_cis',
                       'guild_icon_triangle',
                       'guild_icon_mandalorian']

#texture and localname are given WITHOUT the '.png'
def download_texture(texture, path, localname=None):
    if localname is None:
        localname = texture

    local_img_name = path+'/'+localname+'.png'
    if not os.path.exists(local_img_name):
        swgohgg_img_path = "https://game-assets.swgoh.gg/textures/"
        swgohgg_img_url = swgohgg_img_path+texture+".png"

        golog.log("INFO", "file not found "+local_img_name)
        golog.log("INFO", "> download texture from "+swgohgg_img_url)
        r = requests.get(swgohgg_img_url, allow_redirects=True)
        f = open(local_img_name, 'wb')
        f.write(r.content)
        f.close()

def extract_datacron_levels(datacron):
    """Extract populated level, ability ID and target rule from a DB datacron record."""
    levels = []
    if not isinstance(datacron, dict):
        return levels

    for level in (3, 6, 9):
        value = str(datacron.get("level_" + str(level)) or "").strip()
        if not value:
            continue
        parts = value.split(":", 1)
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            continue
        levels.append({
            "level": level,
            "ability_id": parts[0].strip(),
            "target_rule": parts[1].strip(),
        })
    return levels


def get_datacron_image(datacron):
    """Render a datacron badge, including the scope icon used by the PHP renderer."""
    levels = extract_datacron_levels(datacron)
    if not levels or not datacron.get("setId"):
        return None

    size = PORTRAIT_SIZE
    set_id = int(datacron["setId"])
    suffix = {1: "a", 2: "b", 3: "c", 0: "d"}[set_id % 4]
    background_path = os.path.join("IMAGES", "DATACRONS", "tex.datacron_" + suffix + ".png")
    if not os.path.exists(background_path):
        download_texture("tex.datacron_" + suffix, "IMAGES/DATACRONS")

    try:
        with Image.open(background_path) as source:
            image = source.convert("RGBA").resize((size, size))
    except OSError:
        return None

    # PHP resolves scopeIcon from datacron_icons and loads relative texture
    # names from IMAGES/DATACRONS (including tex.charui_* character icons).
    icon_name = str(datacron.get("scopeIcon") or "").strip()
    icon = None
    icon_path = None
    if icon_name:
        if icon_name.lower().startswith(("http://", "https://")):
            try:
                response = requests.get(icon_name, timeout=15)
                response.raise_for_status()
                with Image.open(io.BytesIO(response.content)) as source:
                    icon = source.convert("RGBA")
            except (requests.RequestException, OSError) as exc:
                golog.log("WAR", "TW_DATACRON_ICON_LOAD_FAILED value=%s error=%s" % (icon_name, exc))
        else:
            normalized = icon_name.replace("\\", "/").lstrip("/")
            if normalized.upper().startswith("IMAGES/"):
                icon_path = normalized
            else:
                # Match html/portrait.php exactly: all relative scopeIcon
                # values, including tex.charui_* character textures, live in
                # IMAGES/DATACRONS.
                if normalized.upper().startswith("DATACRONS/"):
                    normalized = normalized.split("/", 1)[1]
                icon_path = os.path.join("IMAGES", "DATACRONS", normalized)

            # Texture identifiers commonly contain dots (for example,
            # tex.charui_yodadsv). Only treat a recognized image suffix as
            # an existing extension; splitext() mistakes the texture prefix
            # for a filename extension.
            if not icon_path.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                icon_path += ".png"

            if not os.path.exists(icon_path):
                folder = os.path.dirname(icon_path)
                os.makedirs(folder, exist_ok=True)
                texture = os.path.splitext(os.path.basename(icon_path))[0]
                try:
                    download_texture(texture, folder, texture)
                except (OSError, requests.RequestException) as exc:
                    golog.log("WAR", "TW_DATACRON_ICON_DOWNLOAD_FAILED value=%s path=%s error=%s"
                              % (icon_name, icon_path, exc))

            try:
                with Image.open(icon_path) as source:
                    icon = source.convert("RGBA")
            except (OSError, TypeError) as exc:
                golog.log("WAR", "TW_DATACRON_ICON_OPEN_FAILED value=%s path=%s exists=%s error=%s"
                          % (icon_name, icon_path, os.path.exists(icon_path), exc))

        if icon is not None:
            icon_size = int(size * 0.25)
            # Crop to a square and clip the scope icon to a clean circle.
            icon = ImageOps.fit(icon, (icon_size, icon_size), method=Image.LANCZOS)
            circle_mask = Image.new("L", (icon_size, icon_size), 0)
            ImageDraw.Draw(circle_mask).ellipse(
                (0, 0, icon_size - 1, icon_size - 1), fill=255
            )
            icon.putalpha(circle_mask)

            icon_x = (size - icon_size) // 2
            icon_y = int(size * 0.04)
            image.alpha_composite(icon, (icon_x, icon_y))

            # A subtle white outline keeps the circular icon visible against
            # the dark datacron artwork without overpowering the icon itself.
            frame_width = max(1, int(size * 0.008))
            ImageDraw.Draw(image).ellipse(
                (icon_x, icon_y, icon_x + icon_size - 1, icon_y + icon_size - 1),
                outline=(255, 255, 255, 230),
                width=frame_width
            )
            golog.log("INFO", "TW_DATACRON_ICON_RENDERED id=%s value=%s path=%s size=%s"
                      % (datacron.get("id"), icon_name, icon_path, icon.size))
    else:
        golog.log("WAR", "TW_DATACRON_ICON_MISSING id=%s levels=%s"
                  % (datacron.get("id"), [(level["level"], level["target_rule"]) for level in levels]))

    draw = ImageDraw.Draw(image)
    dot_radius = 5
    dot_gap = 11
    total_width = len(levels) * (dot_radius * 2) + max(0, len(levels) - 1) * dot_gap
    start_x = (size - total_width) // 2 + dot_radius
    for index, _level in enumerate(levels):
        x = start_x + index * (dot_radius * 2 + dot_gap)
        y = int(size * 0.88)
        draw.ellipse((x - dot_radius, y - dot_radius, x + dot_radius, y + dot_radius),
                     fill=(255, 255, 255, 255), outline=(40, 40, 40, 255), width=1)

    return image

def get_image_from_id(character_id, dict_unitsList=None):
    character_img_name = 'IMAGES'+os.path.sep+'CHARACTERS'+os.path.sep+character_id+'.png'
    if not os.path.exists(character_img_name):
        if dict_unitsList is None:
            dict_unitsList = data.get("unitsList_dict.json")
        golog.log("WAR", "cannot find image "+character_img_name)
        texture = dict_unitsList[character_id]["thumbnailName"]

        download_texture(texture, "IMAGES/CHARACTERS", character_id)

    try:
        char_img = Image.open(character_img_name)
    except OSError as e:
        golog.log("ERR", "cannot open image "+character_img_name)
        char_img = Image.new('RGBA', (128, 128), (0,0,0,0))

    char_img = char_img.resize((128,128))
    return char_img

def _colorize_guild_logo(source, light_color, dark_color):
    """Replace the light-cyan and dark-blue regions with the two banner colors.

    These textures have a black background, a cyan/light-blue field and
    dark-blue details. Classify by the green-to-blue ratio (not brightness):
    both blue regions can be bright, but only the light region contains green.
    Black pixels are made transparent.
    """
    source = source.convert("RGBA")
    pixels = source.load()
    result = Image.new("RGBA", source.size, (0, 0, 0, 0))
    result_pixels = result.load()

    for y in range(source.height):
        for x in range(source.width):
            red, green, blue, source_alpha = pixels[x, y]

            # Preserve antialiasing while making the original black canvas
            # transparent. The blue channel carries coverage for both colors.
            coverage = max(red, green, blue)
            alpha = min(source_alpha, coverage)
            if alpha == 0:
                continue

            # Light cyan: green and blue are both strong.
            # Dark blue: blue is strong while green remains near zero.
            color = light_color if green > blue * 0.5 else dark_color
            result_pixels[x, y] = color + (alpha,)

    return result

def _guild_logo_edges(logo_img, color):
    # Build edges from the alpha silhouette, not the RGB channels. This avoids
    # FIND_EDGES outlining the transparent canvas or the original blue hues.
    alpha = logo_img.getchannel("A")
    edges = alpha.filter(ImageFilter.FIND_EDGES)
    edges = edges.point(lambda value: min(255, value * 2))
    edge_img = Image.new("RGBA", logo_img.size, color + (0,))
    edge_img.putalpha(edges)
    return edge_img

def get_guild_logo(dict_guild, target_size):
    logo_name = dict_guild["profile"]["bannerLogoId"]
    logo_colors = dict_guild["profile"]["bannerColorId"]

    if logo_colors in dict_colors:
        rgb1_txt = dict_colors[logo_colors][0]
        rgb1 = (int(rgb1_txt[2:4], 16),
                int(rgb1_txt[4:6], 16),
                int(rgb1_txt[6:8], 16))
        rgb2_txt = dict_colors[logo_colors][1]
        rgb2 = (int(rgb2_txt[2:4], 16),
                int(rgb2_txt[4:6], 16),
                int(rgb2_txt[6:8], 16))
    else:
        rgb1 = (255, 255, 255)
        rgb2 = (0, 0, 0)
        golog.log("WAR", "unknown color "+logo_colors)
    rgb1_dark = tuple([int(x/2) for x in rgb1])

    logo_img_name = 'IMAGES'+os.path.sep+'GUILD_LOGOS'+os.path.sep+logo_name+'.png'
    if not os.path.exists(logo_img_name):
        url = 'https://game-assets.swgoh.gg/textures/tex.' + logo_name + ".png"
        golog.log("INFO", "download guild logo from swgoh.gg "+url)
        r = requests.get(url, allow_redirects=True)
        f = open(logo_img_name, 'wb')
        f.write(r.content)
        f.close()

    # Recolor the two blue regions independently. The source black background
    # stays transparent; do not paint a replacement circle behind the logo.
    with Image.open(logo_img_name) as source:
        image = _colorize_guild_logo(source, rgb1, rgb2)

    image = image.resize(target_size)
    return image

def replace_color(img, c1, c2):
    datas = img.getdata()

    new_image_data = []
    for item in datas:
        # change all white (also shades of whites) pixels to yellow
        if item[0:3] == c1:
            if len(item) == 4:
                new_image_data.append((c2[0], c2[1], c2[2], item[3]))
            else:
                new_image_data.append(c2)
        else:
            new_image_data.append(item)
                                              
    # update image data
    img.putdata(new_image_data)

    return img

#Add img2 under img1
def add_vertical(img1, img2):
    if img1 == None:
        return img2
    elif img2 == None:
        return img1

    w1, h1 = img1.size
    w2, h2 = img2.size
    image = Image.new('RGBA', (max(w1, w2), h1+h2), (0,0,0))
    image.paste(img1, (0, 0))
    image.paste(img2, (0, h1))

    return image
    
#Add img2 at the right of img1
def add_horizontal(img1, img2):
    if img1 == None:
        return img2
    elif img2 == None:
        return img1

    w1, h1 = img1.size
    w2, h2 = img2.size
    image = Image.new('RGBA', (w1+w2, max(h1,h2)), (0,0,0))
    image.paste(img1, (0, 0))
    image.paste(img2, (w1, 0))

    return image
    
def get_image_from_defId(character_id, dict_player, game_mode):
    dict_unitsList = data.get("unitsList_dict.json")

    #Get character details
    if character_id in dict_player["rosterUnit"]:
        character = dict_player["rosterUnit"][character_id]

        #CREW
        crew_units = []
        if "crew" in dict_unitsList[character_id] and dict_unitsList[character_id]["crew"]!= None:
            for crew_element in dict_unitsList[character_id]["crew"]:
                crew_id = crew_element["unitId"]
                crew_units.append(dict_player["rosterUnit"][crew_id])

    else:
        character = {"definitionId": character_id, "locked": True}

    portrait_image = get_image_from_unit(character, crew_units, game_mode)
    return portrait_image

########################################
# IN: character: unit as an element of rosterUnit
# IN: crew_units: table of units as an element of rosterUnit, only for ships
# IN: game_mode: string used to display omicrons (CQ, GA, GA3, GA5, RD, TB, TW)
########################################
def get_image_from_unit(character, crew_units, game_mode, dict_unitsList=None):
    if dict_unitsList is None:
        dict_unitsList = data.get("unitsList_dict.json")

    dict_capas = data.get("unit_capa_list.json")

    portrait_image = Image.new('RGBA', (PORTRAIT_SIZE, PORTRAIT_SIZE), (0,0,0))
    portrait_draw = ImageDraw.Draw(portrait_image)
    
    #Get basic image of character
    character_id = character["definitionId"].split(':')[0]
    character_image = get_image_from_id(character_id, dict_unitsList=dict_unitsList)
    character_mask_image = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'mask-circle-128.png')
    portrait_image.paste(character_image, (20, 10), character_mask_image)
    
    if "locked" in character and character["locked"]:
        #character is invalid, display it in red
        red_img = Image.new('RGBA', (PORTRAIT_SIZE, PORTRAIT_SIZE), 'red')
        portrait_image = Image.blend(portrait_image, red_img, 0.5)
        return portrait_image

    #RARITY
    rarity = character["currentRarity"]
    active_star_img = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'star.png')
    inactive_star_img = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'star-inactive.png')
    for cur_rarity in [1, 2, 3, 4, 5, 6, 7]:
        pos_x = cur_rarity*21 - 10
        pos_y = 140
        if rarity >= cur_rarity:
            star_image = active_star_img
        else:
            star_image = inactive_star_img
        portrait_image.paste(star_image, (pos_x, pos_y), star_image)

    combatType = dict_unitsList[character_id]["combatType"]
    forceAlignment = dict_unitsList[character_id]["forceAlignment"]

    if "eraLevel" in character:
        ### ERA CHARACTER - DISPLAY only level
        level = character["eraLevel"]
        level_frame_img = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'eralevel-badge.png')
        #level_frame_img = level_frame_img.resize((40,40))
        portrait_image.paste(level_frame_img, (65, 105), level_frame_img)
        portrait_draw.text((87-8*len(str(level)),110), str(level), (255, 255, 255), font=font24)
    elif combatType == 1:
        ### NON ERA CHARACTER
        #GEAR
        gear = character["currentTier"]
        if gear < 13:
            gear_frame_img = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'g'+str(gear)+'-frame.png')
            gear_frame_img = gear_frame_img.resize((126,126))
            portrait_image.paste(gear_frame_img, (21, 11), gear_frame_img)
        else:
            gear_frame_img = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'g13-frame-atlas.png')
            if forceAlignment == 2:
                gear_frame_img = gear_frame_img.crop((0, 0, 120, 112))
            elif forceAlignment == 3:
                gear_frame_img = gear_frame_img.crop((0, 112, 120, 224))
            else:
                gear_frame_img = gear_frame_img.crop((0, 224, 120, 336))
            gear_frame_img = gear_frame_img.resize((148,148))
            portrait_image.paste(gear_frame_img, (11, 1), gear_frame_img)

        #RELIC
        relic = character["relic"]["currentTier"]-2
        if relic>0:
            relic_frame_img = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'relic-badge-atlas.png')

            #FIRST LOOK IF ULTIMATE ACTIVATED
            ultimate = False
            if "purchaseAbilityId" in character:
                for ability in character["purchaseAbilityId"]:
                    if ability.startswith("ultimateability"):
                        ultimate = True

            #ALLOCATE the right relic badge depending on ultimate, then alignment if no ultimate
            if ultimate:
                relic_frame_img = relic_frame_img.crop((0, 162, 54, 216))
            elif forceAlignment == 2:
                relic_frame_img = relic_frame_img.crop((0, 0, 54, 54))
            elif forceAlignment == 3:
                relic_frame_img = relic_frame_img.crop((0, 54, 54, 108))
            else:
                relic_frame_img = relic_frame_img.crop((0, 108, 54, 162))
            relic_frame_img = relic_frame_img.resize((70,70))
            portrait_image.paste(relic_frame_img, (50, 87), relic_frame_img)
            portrait_draw.text((86-8*len(str(relic)),107), str(relic), (255, 255, 255), font=font24)
        else:
            #LEVEL
            level = character["currentLevel"]
            level_frame_img = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'level-badge.png')
            level_frame_img = level_frame_img.resize((40,40))
            portrait_image.paste(level_frame_img, (64, 107), level_frame_img)
            portrait_draw.text((86-8*len(str(level)),112), str(level), (255, 255, 255), font=font24)

        #ZETAS
        zetas = 0
        for skill in character["skill"]:
            skill_id = skill["id"]
            if ( (skill["tier"]+2) >= dict_capas[character_id][skill_id]["zetaTier"] ):
                zetas += 1
        if zetas != None and zetas>0:
            zeta_frame_img = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'tex.skill_zeta_glow.png')
            zeta_frame_img = zeta_frame_img.resize((60,60))
            portrait_image.paste(zeta_frame_img, (5, 85), zeta_frame_img)
            portrait_draw.text((29,100), str(zetas), (255, 255, 255), font=font24)

        #OMICRONS
        omicrons = 0
        if character_id in dict_capas:
            for skill in character["skill"]:
                skill_id = skill['id']
                skill_tier = skill['tier']+2
                if skill_id in dict_capas[character_id]:
                    if skill_tier >= dict_capas[character_id][skill_id]["omicronTier"]:
                        if game_mode=="" or (dict_capas[character_id][skill_id]["omicronMode"]==game_mode):
                            omicrons += 1
        if omicrons>0:
            omicron_frame_img = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'tex.skill_omicron.png')
            omicron_frame_img = omicron_frame_img.resize((60,60))
            portrait_image.paste(omicron_frame_img, (106, 85), omicron_frame_img)
            portrait_draw.text((130,100), str(omicrons), (255, 255, 255), font=font24)

    else:
        ### NON-ERA SHIP

        #LEVEL
        level = character["currentLevel"]
        level_frame_img = Image.open('IMAGES'+os.path.sep+'PORTRAIT_FRAME'+os.path.sep+'level-badge.png')
        level_frame_img = level_frame_img.resize((40,40))
        portrait_image.paste(level_frame_img, (4, 107), level_frame_img)
        portrait_draw.text((26-8*len(str(level)),112), str(level), (255, 255, 255), font=font24)

    if combatType == 2:
        #CREW
        for crew_unit in crew_units:
            #for crew image, the game_mode is ignored as it serves to display omicrons
            crew_image = get_image_from_unit(crew_unit, None, "")
            portrait_image = add_vertical(portrait_image, crew_image)

    #Orange frame if character unavail
    # Unavail character is tagged with "reserved" and it is applicable with game_mode="TW" only
    # This to prevent displaying a crew in orange because the crew is in defense
    # Display of crew is always done with game_mode=""
    if 'reserved' in character and game_mode=="TW":
        if character['reserved']:
            orange_img = Image.new('RGBA', (PORTRAIT_SIZE, PORTRAIT_SIZE), 'orange')
            portrait_image = Image.blend(portrait_image, orange_img, 0.5)

    return portrait_image

#################################################
# get_image_from_defIds
# list_character_ids: [toon1_ID, toon2_ID, ...]
# dict_player: roster of the player
# tw_territory: 'T1', 'T2', 'F1', ...
#################################################
def get_image_from_defIds(list_character_ids, dict_player, tw_territory, omicron_mode,
                         datacron_id=None):
    dict_unitsList = data.get("unitsList_dict.json")

    player_name = dict_player["name"]

    list_units = []
    for character_id in list_character_ids:
        if character_id in dict_player["rosterUnit"]:
            unit = dict_player["rosterUnit"][character_id]

            #CREW
            crew_units = []
            if "crew" in dict_unitsList[character_id] and dict_unitsList[character_id]["crew"]!= None:
                for crew_element in dict_unitsList[character_id]["crew"]:
                    crew_id = crew_element["unitId"]
                    crew_units.append(dict_player["rosterUnit"][crew_id])
        else:
            unit = {"definitionId": character_id, "locked": True}
            crew_units = []

        list_units.append({"unit": unit, "crew": crew_units})

    # Player datacrons are normalized to a dictionary keyed by their opaque ID.
    # Resolve the requested ID here so callers only need to provide the ID.
    datacron = None
    if datacron_id:
        player_datacrons = dict_player.get("datacron", {})
        if isinstance(player_datacrons, dict):
            datacron = player_datacrons.get(datacron_id)
        elif isinstance(player_datacrons, list):
            datacron = next(
                (item for item in player_datacrons
                 if isinstance(item, dict) and item.get("id") == datacron_id),
                None
            )

    return get_image_from_units(
        list_units, player_name,
        tw_territory=tw_territory,
        omicron_mode=omicron_mode,
        datacron=datacron
    )

def get_image_from_units(list_characters, player_name, tw_territory="", omicron_mode="",
                         team_gp=None, datacron=None):
    list_portrait_images = []
    dict_unitsList = data.get("unitsList_dict.json")

    total_gp = 0
    for unit_crew in list_characters:
        character = unit_crew["unit"]
        crew = unit_crew["crew"]
        if "locked" in character and character["locked"]:
            # no impact on GP
            pass
        elif "gp" in character:
            total_gp += character["gp"]

        character_img = get_image_from_unit(
                character, 
                crew, 
                omicron_mode,
                dict_unitsList=dict_unitsList)

        list_portrait_images.append(character_img)

    if team_gp != None:
        total_gp = team_gp

    if tw_territory != '':
        tw_img = Image.open('IMAGES'+os.path.sep+'TW'+os.path.sep+tw_territory+'.png')
        tw_img.resize((120, 120))
        tw_portrait_image = Image.new('RGBA', (PORTRAIT_SIZE, PORTRAIT_SIZE), (0,0,0))
        tw_portrait_image.paste(tw_img, (24, 24))
        list_portrait_images = [tw_portrait_image] + list_portrait_images

    image_all_portraits = None
    while len(list_portrait_images) > 0:
        line_image = None
        for img in list_portrait_images[:MAX_WIDTH_PORTRAITS]:
            line_image = add_horizontal(line_image, img)
        w, h = line_image.size
        line_image_draw = ImageDraw.Draw(line_image)
        line_image_draw.line([(0,0),(w,0)], fill="white", width=0)
        image_all_portraits = add_vertical(image_all_portraits, line_image)
        if len(list_portrait_images) > MAX_WIDTH_PORTRAITS:
            empty_portrait_image = Image.new('RGBA', (PORTRAIT_SIZE, PORTRAIT_SIZE), (0,0,0))
            list_portrait_images = [empty_portrait_image] + list_portrait_images[MAX_WIDTH_PORTRAITS:]
        else:
            list_portrait_images = []

    complete_player_name = player_name + " - " + str(total_gp)
    w_txt, h_txt = font24.getsize(complete_player_name)
    name_img = Image.new('RGBA', (w_txt+20, NAME_HEIGHT), (0,0,0))
    name_draw = ImageDraw.Draw(name_img)
    name_draw.text((10,5), complete_player_name, (255, 255, 255), font=font24)

    team_img = add_vertical(name_img, image_all_portraits)

    # Append the datacron beside the unit portraits, below the player-name
    # separator. Then redraw the separator across the full combined width.
    datacron_img = get_datacron_image(datacron)
    if datacron_img is not None:
        team_width, team_height = team_img.size
        combined = Image.new(
            "RGBA",
            (team_width + datacron_img.width, max(team_height, NAME_HEIGHT + datacron_img.height)),
            (0, 0, 0, 255)
        )
        combined.paste(team_img, (0, 0))
        combined.paste(datacron_img, (team_width, NAME_HEIGHT), datacron_img)
        ImageDraw.Draw(combined).line(
            [(0, NAME_HEIGHT), (combined.width - 1, NAME_HEIGHT)],
            fill="white", width=1
        )
        team_img = combined

    return team_img

#######################
def get_result_image_from_images(img1_url, img1_size, img2_url, img2_sizes, idx_img2):
    img1 = Image.open(requests.get(img1_url, stream=True).raw)
    w1, h1 = img1.size
    img2 = Image.open(requests.get(img2_url, stream=True).raw)
    w2, h2 = img2.size

    
    #Get attacker team
    attacker_img = img1.crop((0, 0, w1, img1_size))
    
    #Get defender team / remove the letter before the name
    img2_top = sum(img2_sizes[:idx_img2])
    img2_bottom = sum(img2_sizes[:idx_img2+1])
    defender_img = img2.crop((0, img2_top, w2, img2_bottom))

    #Merge images
    result_image = add_vertical(attacker_img, defender_img)

    return result_image

def get_image_from_eqpt_id(eqpt_id):
    dict_eqpt = data.get("eqpt_dict.json")
    dict_tier_color = {0: "#000000", 
                       1: "#97d2d3", 
                       2: "#aff65b",
                       4: "#51bcf6",
                       7: "#844df1",
                       9: "#844df1",
                       11: "#844df1",
                       12: "#f1c752"}

    eqpt_img_name = 'IMAGES'+os.path.sep+'EQUIPMENT'+os.path.sep+eqpt_id+'.png'
    print(eqpt_img_name)
    if not os.path.exists(eqpt_img_name):
        eqpt_asset_id = dict_eqpt[eqpt_id]["iconKey"]
        if "tier" in dict_eqpt[eqpt_id]:
            eqpt_tier = dict_eqpt[eqpt_id]["tier"]
        else:
            eqpt_tier = 0
        if "mark" in dict_eqpt[eqpt_id]:
            eqpt_mk = dict_eqpt[eqpt_id]["mark"]
        else:
            eqpt_mk = ""
        swgohgg_img_url = "https://game-assets.swgoh.gg/textures/" + eqpt_asset_id + ".png"
        golog.log("INFO", "download equipment image from swgoh.gg "+swgohgg_img_url)
        r = requests.get(swgohgg_img_url, allow_redirects=True)
        img = Image.open(io.BytesIO(r.content))
        img = img.resize((34,34)) #should not be useful, but safety net

        #Create image with background as color of the tier
        colored_eqpt = Image.new("RGBA", (40,40), dict_tier_color[eqpt_tier])
        img_draw = ImageDraw.Draw(colored_eqpt)

        #Draw black rectangle in the middle
        img_draw.rectangle((3,3,37,37), fill=(0,0,0))

        #put gear image (potentially with transparency) in the center
        colored_eqpt.paste(img, (3, 3), img)

        #put Mk at top right
        mk_size = font8.getsize(eqpt_mk)
        img_draw.text((5+40/2-mk_size[0]/2, 5+3), eqpt_mk, (255, 255, 255), font=font8)

        # Save colored gear
        colored_eqpt.save(eqpt_img_name)

    else:
        colored_eqpt = Image.open(eqpt_img_name)

    return colored_eqpt

def get_image_from_eqpt_count(eqpt_id, needed_count, owned=None):
    dict_eqpt = data.get("eqpt_dict.json")
    FRE_FR = data.get("FRE_FR.json")

    image = Image.new('RGBA', (400, 50), (0,0,0))
    image_draw = ImageDraw.Draw(image)

    # PASTE (image, position, mask)
    eqpt_img = get_image_from_eqpt_id(eqpt_id)
    image.paste(eqpt_img, (5,5), eqpt_img)
    eqpt_nameKey = dict_eqpt[eqpt_id]["nameKey"]
    eqpt_name = FRE_FR[eqpt_nameKey]
    eqpt_words = eqpt_name.split(" ")

    line_size = 0
    MAX_LINE_SIZE=200
    txt_lines = []
    cur_line = eqpt_words[0]
    for word in eqpt_words[1:]:
        if font12.getsize(cur_line+" "+word)[0] < MAX_LINE_SIZE:
            cur_line += " " + word
        else:
            txt_lines.append(cur_line)
            cur_line = word
    txt_lines.append(cur_line)

    line_height = font12.getsize(cur_line)[1]
    image_draw.text((50,25-(len(txt_lines)*line_height)/2), "\n".join(txt_lines), (255, 255, 255), font=font12)

    if owned!=None:
        #needed and owned
        image_draw.text((50+MAX_LINE_SIZE+20, 25-line_height), str(needed_count)+" ("+str(owned)+")", (255, 255, 255), font=font12)

        #Need to farm
        image_draw.text((50+MAX_LINE_SIZE+70, 25-line_height), "> "+str(max(0,needed_count-owned)), (255, 255, 255), font=font12)
    else:
        image_draw.text((50+MAX_LINE_SIZE+20, 25-line_height), str(needed_count), (255, 255, 255), font=font12)

    # Farm locations
    farm_locations = ""
    if "lookupMission" in dict_eqpt[eqpt_id]:
        for mission in dict_eqpt[eqpt_id]["lookupMission"]:
            #print(mission)
            cId = mission["missionIdentifier"]["campaignId"]
            if cId.startswith("C01"):
                if cId[3:] == "L":
                    mission_farm = "LS-"
                elif cId[3:] == "D":
                    mission_farm = "DS-"
                elif cId[3:] == "H":
                    mission_farm = "C-"
                else: #SP
                    mission_farm = "FL-"

                cDifficulty = mission["missionIdentifier"]["campaignNodeDifficulty"]
                mission_farm += cDifficulty[0]

                cMapId = mission["missionIdentifier"]["campaignMapId"]
                mission_farm += cMapId[-1]

                cMissionId = mission["missionIdentifier"]["campaignMissionId"]
                mission_farm += "ABCDEFGHIJKL"[int(cMissionId[-2:])-1]
                #print(mission_farm)
                farm_locations += mission_farm + " "

    image_draw.text((50+MAX_LINE_SIZE+20, 25), farm_locations, (255, 255, 255), font=font12)

    return image

def get_image_from_eqpt_list(eqpt_list, display_owned=False):
    list_eqpt_images = []
    for eqpt in eqpt_list:
        if display_owned:
            if eqpt[1]>eqpt[2]:
                img = get_image_from_eqpt_count(eqpt[0], eqpt[1], owned=eqpt[2])
            else:
                img = None
        else:
            img = get_image_from_eqpt_count(eqpt[0], eqpt[1])

        if img!=None:
            list_eqpt_images.append(img)

    eqpt_list_img = list_eqpt_images[0]
    for img in list_eqpt_images[1:]:
        eqpt_list_img = add_vertical(eqpt_list_img, img)

    return eqpt_list_img

def get_image_from_textline(text, font=None, color=None, width=None):
    if color==None:
        color="black"
    if text=="":
        text=" "

    #Create image
    image = Image.new('RGBA', (1,1), color)
    image_draw = ImageDraw.Draw(image)

    #Resize image
    img_box = image_draw.textbbox((0,0), text, font=font)

    if width==None:
        img_width = img_box[2]
    else:
        img_width = width
    img_height = img_box[3]
    image = image.resize((img_width, img_height))
    image_draw = ImageDraw.Draw(image)

    #Draw text
    image_draw.text((0,0), text, fill=(255, 255, 255), font=font)

    return image


###############################
#IN: text_table: may be a list of lines OR a big text on several lines
#OUT: an image, with text in white
###############################
def get_image_from_texttable(text_table, line_colors=None):
    list_line_images = []

    if type(text_table)==str:
        text_table = text_table.strip()
        text_lines = text_table.split("\n")
    elif type(text_table)==list:
        text_lines = text_table
        print(text_lines)
        text_table = "\n".join(text_lines)
    else:
        return 1, "Unknown type for text_table", None

    #Get width of global text
    image = Image.new('RGBA', (1,1), (0,0,0)) #create image to get an ImageDraw
    image_draw = ImageDraw.Draw(image) # create imagedraw to use textbbox
    img_box = image_draw.multiline_textbbox((0,0), text_table, font=courier24, spacing=LINE_SPACING)
    text_width = img_box[2]

    if line_colors == None:
        line_colors = ["black"] * len(text_table)

    elif len(text_lines) != len(line_colors):
        golog.log("ERR", "xxx"+text_table+"xxx")
        golog.log("ERR", line_colors)
        return 1, "Inconsistent size between text and colors", None

    for i_line in range(len(text_lines)):
        line = text_lines[i_line]
        color = line_colors[i_line]
        img = get_image_from_textline(line, color=color, font=courier24, width=text_width)
        list_line_images.append(img)


    image = list_line_images[0]
    for img in list_line_images[1:]:
        image = add_vertical(image, img)

    return 0, "", image
