"""Extract the eraDefinition collection from GameData without modifying it."""

import json
import sys

try:
    from SCRIPTS.game_data_utils import load_game_data
except ModuleNotFoundError:  # Support direct execution: python SCRIPTS/creat_era_definition.py
    from game_data_utils import load_game_data


game_data = load_game_data(sys.argv[1])

with open("DATA/era_definition.json", "w", encoding="utf-8") as output_file:
    json.dump(game_data["eraDefinition"], output_file, ensure_ascii=False, indent=4)
    output_file.write("\n")
