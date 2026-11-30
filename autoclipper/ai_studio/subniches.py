"""The 10 micro-variable sub-niches of "Funny Roblox Stories".

Every sub-niche is the same format (a fast, chaotic, Halal comedy story with blocky 3D characters). They differ only
in a few small variables, so the weekly evolver can tell which variable values your audience likes:
  hook_style        how the first 2 seconds grab attention
  archetype         who the main character is
  escalation_speed  how fast the chaos ramps up
  twist_timing      when the twist lands
  voice_energy      how loud and fast the voices are
  ending            how the story pays off
"""
import copy
import json
import time

from common import STUDIO_DATA

VARIABLE_SPACE = {
    "hook_style": ["cold_open_scream", "question_to_viewer", "fake_out_calm", "countdown", "mid_action"],
    "archetype": ["undercover_admin", "scammer", "noob", "pro", "worker", "fake_poor_rich", "strict_teacher",
                  "pacifist", "detective", "neighbor"],
    "escalation_speed": ["slow_burn", "medium", "instant_chaos"],
    "twist_timing": ["early", "middle", "last_3_seconds"],
    "voice_energy": ["calm", "normal", "hyper", "chaotic"],
    "ending": ["instant_karma", "wholesome_lesson", "role_reversal", "everyone_wins", "cliffhanger"],
}

DEFAULT_SUBNICHES = [
    {"id": "undercover-admin-trolling", "name": "Undercover Admin Trolling",
     "premise": "A secret game admin disguises as a clueless new player and uses silly admin powers to teach rude "
                "players a harmless lesson.",
     "setting": "a busy Roblox lobby with spawn pads and a giant leaderboard",
     "variables": {"hook_style": "fake_out_calm", "archetype": "undercover_admin", "escalation_speed": "medium",
                   "twist_timing": "last_3_seconds", "voice_energy": "hyper", "ending": "role_reversal"}},
    {"id": "adopt-me-scammer-karma", "name": "Adopt Me Scammer Instant Karma",
     "premise": "A greedy trader tries to scam a kind player out of a rare pet and instantly gets karma in a funny way.",
     "setting": "a colourful pet-trading plaza with trade booths",
     "variables": {"hook_style": "question_to_viewer", "archetype": "scammer", "escalation_speed": "instant_chaos",
                   "twist_timing": "middle", "voice_energy": "chaotic", "ending": "instant_karma"}},
    {"id": "noob-vs-pro-twist", "name": "1 IQ Noob vs Pro Twist",
     "premise": "A cocky pro laughs at a clueless noob, but the noob accidentally wins every challenge.",
     "setting": "an obstacle arena with lava pits made of glowing orange blocks",
     "variables": {"hook_style": "cold_open_scream", "archetype": "noob", "escalation_speed": "medium",
                   "twist_timing": "last_3_seconds", "voice_energy": "hyper", "ending": "role_reversal"}},
    {"id": "fast-food-shift-wrong", "name": "Roblox Fast-Food Shift Gone Wrong",
     "premise": "A new worker's first shift at a blocky burger restaurant turns into total kitchen chaos.",
     "setting": "a blocky fast-food restaurant kitchen with burgers, fries and a drive-through window",
     "variables": {"hook_style": "mid_action", "archetype": "worker", "escalation_speed": "instant_chaos",
                   "twist_timing": "middle", "voice_energy": "chaotic", "ending": "everyone_wins"}},
    {"id": "fake-bacon-hair-millionaire", "name": "Fake Bacon Hair Millionaire",
     "premise": "Everyone mocks a basic-avatar player, who turns out to be secretly rich and humble.",
     "setting": "a shiny city server with a giant mansion and sports cars",
     "variables": {"hook_style": "fake_out_calm", "archetype": "fake_poor_rich", "escalation_speed": "slow_burn",
                   "twist_timing": "last_3_seconds", "voice_energy": "normal", "ending": "wholesome_lesson"}},
    {"id": "strict-detention-chaos", "name": "Strict Roblox Detention Chaos",
     "premise": "A super strict principal runs detention, and every rule he makes backfires on him.",
     "setting": "a blocky school classroom with desks, a chalkboard and a big wall clock",
     "variables": {"hook_style": "countdown", "archetype": "strict_teacher", "escalation_speed": "medium",
                   "twist_timing": "middle", "voice_energy": "hyper", "ending": "role_reversal"}},
    {"id": "glitched-obby-panic", "name": "Glitched Obby Panic",
     "premise": "An obstacle course starts glitching and the players panic as the level does impossible things.",
     "setting": "a floating obstacle course in the sky with glitchy flickering blocks",
     "variables": {"hook_style": "cold_open_scream", "archetype": "pro", "escalation_speed": "instant_chaos",
                   "twist_timing": "early", "voice_energy": "chaotic", "ending": "cliffhanger"}},
    {"id": "pacifist-in-chaos-server", "name": "Peaceful Pacifist in Chaos Server",
     "premise": "A calm, polite player joins the most chaotic server and politely calms everyone down.",
     "setting": "a messy town server with traffic cones, bouncy pads and silly vehicles everywhere",
     "variables": {"hook_style": "fake_out_calm", "archetype": "pacifist", "escalation_speed": "slow_burn",
                   "twist_timing": "middle", "voice_energy": "calm", "ending": "wholesome_lesson"}},
    {"id": "mm2-detective-fail", "name": "MM2 Detective Fail",
     "premise": "A confident detective investigates who stole the server's golden trophy and gets every clue wrong. "
                "No weapons, no harm: it is a missing-item mystery.",
     "setting": "a cosy mansion map with a library, kitchen and a glass trophy case",
     "variables": {"hook_style": "question_to_viewer", "archetype": "detective", "escalation_speed": "medium",
                   "twist_timing": "last_3_seconds", "voice_energy": "normal", "ending": "role_reversal"}},
    {"id": "brookhaven-neighbor-feud", "name": "Brookhaven Neighbor Feud",
     "premise": "Two neighbours try to out-build each other's houses and the feud escalates absurdly.",
     "setting": "a sunny suburban street with two blocky houses side by side",
     "variables": {"hook_style": "mid_action", "archetype": "neighbor", "escalation_speed": "instant_chaos",
                   "twist_timing": "middle", "voice_energy": "hyper", "ending": "everyone_wins"}},
]

PATH = STUDIO_DATA / "subniches.json"


def load():
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
        if data.get("active"):
            return data
    except Exception:
        pass
    return {"version": 1, "updated": time.time(), "active": copy.deepcopy(DEFAULT_SUBNICHES), "archived": []}


def save(data):
    import jsonstore

    data["updated"] = time.time()
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    jsonstore.record_file("studio/subniches.json", data)


def active():
    return load()["active"]


def get(sub_id):
    data = load()
    for s in data["active"] + data.get("archived", []):
        if s["id"] == sub_id:
            return s
    return None
