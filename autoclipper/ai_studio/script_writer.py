"""Comedy script writer for the Roblox story channel.

1. Free Groq (llama-3.3-70b) or Google AI Studio (Gemini) with a strict Halal system prompt and a JSON schema.
2. If no key is set, a call fails, or the script fails the Halal text check twice, the built-in writer assembles a
   complete story from hand-written beats for the sub-niche, arranged by its micro-variables (hook style,
   escalation speed, twist timing, ending). The built-in writer always works offline.

Script format:
{"title", "logline", "hook",
 "characters": [{"id", "name", "look", "voice"}],
 "scenes": [{"setting", "shots": [{"char", "line", "emotion", "action", "sfx", "visual"}]}]}
action: still | zoom_in | shake | bounce | pan        sfx: boom | bonk | oof | whoosh | gasp | applause | none
"""
import json
import random
import re

import requests

from common import get_logger, get_setting

from . import halal_text

log = get_logger("studio.script")
ACTIONS = ("still", "zoom_in", "shake", "bounce", "pan")
SFX = ("boom", "bonk", "oof", "whoosh", "gasp", "applause", "none")
VOICE_KEYS = ("kid", "teen", "deep", "sly", "calm", "narrator")

CHARACTERS = {
    "narrator": {"name": "Narrator", "look": "", "voice": "narrator"},
    "noob": {"name": "Noob", "look": "classic yellow-skinned blocky noob avatar with a blue shirt and green trousers, "
             "big innocent eyes", "voice": "kid"},
    "pro": {"name": "ProGamer", "look": "blocky avatar in a black hoodie, long black trousers and red headphones, "
            "smug grin", "voice": "teen"},
    "admin": {"name": "Admin", "look": "blocky avatar in a plain grey hoodie and grey trousers, later wearing a "
              "golden crown and a glowing blue cape", "voice": "deep"},
    "scammer": {"name": "Scammy", "look": "blocky avatar with sunglasses and a flashy purple tracksuit, sneaky smile",
                "voice": "sly"},
    "trader": {"name": "Tommy", "look": "small blocky avatar in a green cap, orange long-sleeved shirt and jeans, "
               "cheerful", "voice": "kid"},
    "worker": {"name": "Benny", "look": "blocky avatar in a red fast-food uniform with long sleeves and a paper hat",
               "voice": "teen"},
    "manager": {"name": "Manager Mike", "look": "tall blocky avatar in a blue long-sleeved manager shirt, tie and "
                "trousers, holding a clipboard", "voice": "deep"},
    "bacon": {"name": "Benji", "look": "basic blocky avatar with brown swoopy bacon-hair hairstyle, plain green "
              "long-sleeved shirt and jeans", "voice": "teen"},
    "richkid": {"name": "Richie", "look": "blocky avatar in a shiny gold jacket, trousers and sunglasses",
                "voice": "sly"},
    "principal": {"name": "Principal Stern", "look": "blocky avatar in a brown suit with glasses and a big mustache, "
                  "very serious", "voice": "deep"},
    "student": {"name": "Max", "look": "blocky student avatar in a blue hoodie and jeans with a backpack and messy "
                "hair", "voice": "kid"},
    "pacifist": {"name": "Zen", "look": "blocky avatar in a calm white long-sleeved hoodie and trousers, peaceful "
                 "smile", "voice": "calm"},
    "chaos": {"name": "Turbo", "look": "blocky avatar in a neon orange racing suit and helmet", "voice": "teen"},
    "detective": {"name": "Detective Dan", "look": "blocky avatar in a tan trench coat and detective hat holding a "
                  "magnifying glass", "voice": "narrator"},
    "neighbor_a": {"name": "Gary", "look": "blocky avatar in a striped long-sleeved polo, trousers and a tool belt",
                   "voice": "deep"},
    "neighbor_b": {"name": "Larry", "look": "blocky avatar in a green cardigan and trousers holding a paint roller",
                   "voice": "teen"},
}

# Hand-written beats per root sub-niche: (character, line, emotion, action, sfx)
BEATS = {
    "undercover-admin-trolling": {
        "cast": ["admin", "pro", "noob"],
        "hook": [("pro", "Look at this noob in a grey hoodie. Zero items, zero skill.", "smug", "zoom_in", "whoosh")],
        "setup": [("admin", "Hi! I'm new. How do I jump?", "innocent", "still", "none"),
                  ("noob", "Bro, be nice. Everyone starts somewhere.", "worried", "still", "none")],
        "escalation": [("pro", "Watch me take his spawn spot. Too easy!", "laughing", "bounce", "bonk"),
                       ("admin", "Oh no... my spawn spot... anyway, gravity is now off.", "calm", "pan", "whoosh"),
                       ("pro", "WHY AM I FLOATING?! PUT ME DOWN!", "panicked", "shake", "gasp"),
                       ("admin", "Hmm, maybe the floor should be bouncy too.", "thinking", "bounce", "boom")],
        "twist": [("narrator", "The noob in the grey hoodie... was the ADMIN the whole time.", "dramatic", "zoom_in",
                   "boom")],
        "endings": {
            "role_reversal": [("pro", "Okay okay! I'll be nice to every new player! I promise!", "begging",
                               "shake", "oof"),
                              ("admin", "Good. Now you're the one with zero items.", "smug", "zoom_in", "boom")],
            "instant_karma": [("pro", "My whole inventory is... a single potato?!", "shocked", "zoom_in", "boom")],
            "wholesome_lesson": [("admin", "Be kind to new players. You never know who they are.", "calm", "still",
                                  "applause")],
            "everyone_wins": [("admin", "Free admin cape for everyone who was kind today!", "happy", "bounce",
                               "applause")],
            "cliffhanger": [("pro", "Wait... if he's the admin... who is THAT guy?", "shocked", "zoom_in", "gasp")]},
        "title": "Admin Pretends To Be A Noob",
    },
    "adopt-me-scammer-karma": {
        "cast": ["scammer", "trader", "narrator"],
        "hook": [("scammer", "Psst. Want to trade your legendary pet for this... amazing rock?", "sneaky", "zoom_in",
                  "whoosh")],
        "setup": [("trader", "A rock? Is it a special rock?", "curious", "still", "none"),
                  ("scammer", "The rarest rock. Trust me. I'm a very honest trader.", "sly", "still", "none")],
        "escalation": [("trader", "Hmm... I don't know. My pet is my best friend.", "unsure", "still", "none"),
                       ("scammer", "Fine! The rock AND a sticker. Final offer!", "pushy", "bounce", "bonk"),
                       ("scammer", "Quick, press accept before the server restarts!", "panicked", "shake", "gasp"),
                       ("trader", "My mom says always check the trade window twice.", "smart", "zoom_in", "none")],
        "twist": [("narrator", "Plot twist: the trade window was upside down the whole time.", "dramatic", "pan",
                   "boom")],
        "endings": {
            "instant_karma": [("scammer", "WAIT! I just traded MY legendary pet for the rock?!", "shocked", "shake",
                               "boom"),
                              ("trader", "Thanks for the pet! It's very honest.", "happy", "bounce", "applause")],
            "wholesome_lesson": [("narrator", "Honest trades only. Scammers always lose in the end.", "calm",
                                  "still", "applause")],
            "role_reversal": [("trader", "Want to trade your pet for this sticker?", "sneaky", "zoom_in", "boom")],
            "everyone_wins": [("trader", "Let's just trade fair and both get cool pets!", "happy", "bounce",
                               "applause")],
            "cliffhanger": [("scammer", "This rock... is glowing?! What is it?!", "shocked", "zoom_in", "gasp")]},
        "title": "Scammer Gets Instant Karma",
    },
    "noob-vs-pro-twist": {
        "cast": ["pro", "noob", "narrator"],
        "hook": [("pro", "One-v-one me, noob. Loser has to wear the default avatar forever.", "smug", "zoom_in",
                  "whoosh")],
        "setup": [("noob", "Okay! Which button is jump again?", "innocent", "still", "none")],
        "escalation": [("pro", "Round one: the lava jump. Watch and learn.", "confident", "pan", "whoosh"),
                       ("noob", "Oops, I tripped... and landed on the finish?", "confused", "bounce", "bonk"),
                       ("pro", "That was LUCK! Round two, the speed run!", "angry", "shake", "gasp"),
                       ("noob", "I pressed the wrong key and teleported to the end.", "innocent", "zoom_in", "boom")],
        "twist": [("narrator", "The noob's keyboard was upside down. He had been playing on hard mode.", "dramatic",
                   "zoom_in", "boom")],
        "endings": {
            "role_reversal": [("pro", "Teach me, master. Which button is jump?", "begging", "zoom_in", "oof")],
            "instant_karma": [("pro", "Wait, I have to wear the default avatar NOW?!", "shocked", "shake", "boom")],
            "wholesome_lesson": [("noob", "Everyone's a noob at first. Let's play together!", "happy", "bounce",
                                  "applause")],
            "everyone_wins": [("noob", "Rematch, but this time we team up!", "happy", "bounce", "applause")],
            "cliffhanger": [("noob", "Now let's try it with my eyes open.", "innocent", "zoom_in", "gasp")]},
        "title": "Noob Destroys Pro By Accident",
    },
    "fast-food-shift-wrong": {
        "cast": ["worker", "manager", "noob"],
        "hook": [("manager", "Benny, it's your first shift. What could possibly go wrong?", "calm", "still",
                  "whoosh")],
        "setup": [("worker", "Easy! Burger, fries, smile. I've got this.", "confident", "bounce", "none")],
        "escalation": [("noob", "Hi! One burger, please. With extra everything.", "happy", "still", "none"),
                       ("worker", "Extra everything... okay... the grill is on fire... with ketchup?!", "panicked",
                        "shake", "gasp"),
                       ("manager", "Why is the drive-through line going through the KITCHEN?!", "shocked", "zoom_in",
                        "boom"),
                       ("worker", "I'm making fries! I'm making ALL the fries!", "chaotic", "shake", "bonk")],
        "twist": [("narrator", "Benny accidentally invented the world's tallest burger.", "dramatic", "zoom_in",
                   "boom")],
        "endings": {
            "everyone_wins": [("manager", "Benny... this is genius. Employee of the month!", "amazed", "bounce",
                               "applause")],
            "instant_karma": [("worker", "Wait... I have to clean ALL of this?", "shocked", "zoom_in", "oof")],
            "wholesome_lesson": [("manager", "Mistakes happen. What matters is you kept trying.", "calm", "still",
                                  "applause")],
            "role_reversal": [("worker", "Manager Mike, your shift starts now. Good luck!", "smug", "zoom_in",
                               "boom")],
            "cliffhanger": [("noob", "Can I get that... with extra everything again?", "innocent", "zoom_in",
                             "gasp")]},
        "title": "First Day At Roblox Burger Job",
    },
    "fake-bacon-hair-millionaire": {
        "cast": ["bacon", "richkid", "narrator"],
        "hook": [("richkid", "Ew, a bacon hair. Did you get lost on the way to the free items?", "smug", "zoom_in",
                  "whoosh")],
        "setup": [("bacon", "I just like the simple style.", "calm", "still", "none")],
        "escalation": [("richkid", "I have a gold jacket. You have... a green shirt.", "laughing", "bounce", "bonk"),
                       ("bacon", "That's nice. Is that your car?", "calm", "pan", "none"),
                       ("richkid", "It's the fastest car in the server. You couldn't afford the wheels.", "smug",
                        "zoom_in", "none")],
        "twist": [("narrator", "The bacon hair... owned the whole server. And the mansion. And the car shop.",
                   "dramatic", "zoom_in", "boom")],
        "endings": {
            "wholesome_lesson": [("bacon", "Being humble is the real flex. Want a ride?", "kind", "bounce",
                                  "applause")],
            "instant_karma": [("richkid", "My car... was rented from HIS shop?!", "shocked", "shake", "boom")],
            "role_reversal": [("richkid", "Teach me how to be a bacon hair!", "begging", "zoom_in", "oof")],
            "everyone_wins": [("bacon", "Free mansion tours for everyone!", "happy", "bounce", "applause")],
            "cliffhanger": [("bacon", "Wait until you see my second account.", "smug", "zoom_in", "gasp")]},
        "title": "Bacon Hair Was Secretly Rich",
    },
    "strict-detention-chaos": {
        "cast": ["principal", "student", "noob"],
        "hook": [("principal", "Detention starts in three... two... one. NO talking!", "strict", "zoom_in", "boom")],
        "setup": [("student", "I only sneezed in class!", "upset", "still", "none")],
        "escalation": [("principal", "New rule: no sneezing. No blinking. No breathing loudly!", "strict", "shake",
                        "bonk"),
                       ("noob", "Sir, your mustache just fell into your coffee.", "innocent", "zoom_in", "gasp"),
                       ("principal", "New rule: nobody saw that!", "panicked", "shake", "oof"),
                       ("student", "Sir, the clock is running backwards!", "shocked", "pan", "whoosh")],
        "twist": [("narrator", "The principal had been locked in detention himself, by his own rules.", "dramatic",
                   "zoom_in", "boom")],
        "endings": {
            "role_reversal": [("student", "New rule: the principal stays after class!", "smug", "zoom_in", "boom")],
            "instant_karma": [("principal", "I gave MYSELF detention?!", "shocked", "shake", "boom")],
            "wholesome_lesson": [("principal", "Maybe fewer rules and more kindness. Class dismissed!", "calm",
                                  "still", "applause")],
            "everyone_wins": [("principal", "Detention is cancelled! Everyone gets extra break time!", "happy",
                               "bounce", "applause")],
            "cliffhanger": [("noob", "Sir... who is the principal's principal?", "innocent", "zoom_in", "gasp")]},
        "title": "Strictest Principal In Roblox",
    },
    "glitched-obby-panic": {
        "cast": ["pro", "noob", "narrator"],
        "hook": [("pro", "WHY IS THE FLOOR UPSIDE DOWN?!", "panicked", "shake", "boom")],
        "setup": [("noob", "Is the obby supposed to have a sky floor?", "confused", "still", "none")],
        "escalation": [("pro", "The checkpoint just ran away from me!", "panicked", "shake", "gasp"),
                       ("noob", "The jump pad is jumping on ITS OWN!", "shocked", "bounce", "bonk"),
                       ("pro", "My character is moonwalking! I'm not pressing anything!", "chaotic", "pan", "whoosh"),
                       ("noob", "I think the obby is trying to say hello.", "innocent", "zoom_in", "none")],
        "twist": [("narrator", "The glitch was a noob pressing every button in the level editor.", "dramatic",
                   "zoom_in", "boom")],
        "endings": {
            "cliffhanger": [("pro", "Wait... if he's here... who is editing the level now?!", "shocked", "zoom_in",
                             "gasp")],
            "instant_karma": [("pro", "And now I'm stuck in a wall. Great.", "annoyed", "shake", "oof")],
            "wholesome_lesson": [("noob", "Sorry! I'll ask before pressing big red buttons.", "kind", "still",
                                  "applause")],
            "role_reversal": [("noob", "My turn to be the pro. Follow me!", "confident", "bounce", "boom")],
            "everyone_wins": [("pro", "Honestly? Best obby ever. Again!", "happy", "bounce", "applause")]},
        "title": "This Obby Is Glitching",
    },
    "pacifist-in-chaos-server": {
        "cast": ["pacifist", "chaos", "noob"],
        "hook": [("pacifist", "A calm, peaceful day in the server... right?", "calm", "still", "whoosh")],
        "setup": [("chaos", "Out of the way! I'm driving a shopping cart at maximum speed!", "chaotic", "pan",
                   "whoosh")],
        "escalation": [("noob", "Someone turned all the floors into bouncy pads!", "panicked", "bounce", "bonk"),
                       ("pacifist", "Friends, maybe we could all take one deep breath.", "calm", "still", "none"),
                       ("chaos", "NO TIME FOR BREATHING! The cones are multiplying!", "chaotic", "shake", "gasp"),
                       ("pacifist", "I brought cookies for everyone.", "calm", "zoom_in", "none")],
        "twist": [("narrator", "The cookies were so calming the whole server sat down in silence.", "dramatic",
                   "zoom_in", "boom")],
        "endings": {
            "wholesome_lesson": [("chaos", "Wow... being calm is kind of nice.", "surprised", "still", "applause")],
            "role_reversal": [("chaos", "Now I'M the peaceful one. Hello, friends.", "calm", "zoom_in", "boom")],
            "instant_karma": [("chaos", "And my cart rolled away without me.", "annoyed", "pan", "oof")],
            "everyone_wins": [("pacifist", "Cookies for everyone! Even the cones!", "happy", "bounce", "applause")],
            "cliffhanger": [("noob", "Wait... where did the cookies come from?", "curious", "zoom_in", "gasp")]},
        "title": "Calmest Player In The Craziest Server",
    },
    "mm2-detective-fail": {
        "cast": ["detective", "noob", "chaos"],
        "hook": [("detective", "Who stole the golden trophy? I will solve this in ten seconds.", "confident",
                  "zoom_in", "whoosh")],
        "setup": [("noob", "Detective, the trophy case is empty!", "worried", "still", "none")],
        "escalation": [("detective", "Clue one: a crumb. The thief is clearly a cookie.", "serious", "zoom_in",
                        "bonk"),
                       ("chaos", "I was racing laps outside the whole time!", "chaotic", "pan", "whoosh"),
                       ("detective", "Suspicious! Nobody races that innocently!", "dramatic", "shake", "gasp"),
                       ("noob", "Sir, you're standing on the trophy.", "innocent", "zoom_in", "none")],
        "twist": [("narrator", "The detective had put the trophy in his own pocket to keep it safe.", "dramatic",
                   "zoom_in", "boom")],
        "endings": {
            "role_reversal": [("noob", "Case closed. I'm the detective now.", "smug", "zoom_in", "boom")],
            "instant_karma": [("detective", "I just arrested... myself?", "shocked", "shake", "oof")],
            "wholesome_lesson": [("detective", "Never accuse anyone without real proof.", "calm", "still",
                                  "applause")],
            "everyone_wins": [("detective", "Trophy found! Party snacks for everyone!", "happy", "bounce",
                               "applause")],
            "cliffhanger": [("chaos", "Then who took the silver trophy?", "curious", "zoom_in", "gasp")]},
        "title": "Worst Detective In Roblox",
    },
    "brookhaven-neighbor-feud": {
        "cast": ["neighbor_a", "neighbor_b", "narrator"],
        "hook": [("neighbor_a", "Larry built a fence one block taller than mine. This means WAR.", "angry",
                  "zoom_in", "boom")],
        "setup": [("neighbor_b", "It's just a fence, Gary.", "calm", "still", "none")],
        "escalation": [("neighbor_a", "Then I'll build a SECOND floor!", "determined", "bounce", "bonk"),
                       ("neighbor_b", "Then I'll build a third floor and a slide!", "smug", "pan", "whoosh"),
                       ("neighbor_a", "My house now has a helipad and a ball pit!", "chaotic", "shake", "gasp"),
                       ("neighbor_b", "Mine reaches the CLOUDS!", "chaotic", "zoom_in", "boom")],
        "twist": [("narrator", "Both houses got so tall they joined together at the top.", "dramatic", "zoom_in",
                   "boom")],
        "endings": {
            "everyone_wins": [("neighbor_a", "So... we're roommates now?", "awkward", "still", "applause"),
                              ("neighbor_b", "Best neighbours ever!", "happy", "bounce", "applause")],
            "instant_karma": [("neighbor_a", "And now I have to climb 400 stairs to get home.", "tired", "shake",
                               "oof")],
            "wholesome_lesson": [("neighbor_b", "Maybe building together beats building against.", "calm",
                                  "still", "applause")],
            "role_reversal": [("neighbor_b", "Gary... your fence is taller than mine now.", "shocked", "zoom_in",
                               "boom")],
            "cliffhanger": [("narrator", "Then a third neighbour moved in.", "dramatic", "zoom_in", "gasp")]},
        "title": "Neighbour Feud Gets Out Of Hand",
    },
}

HOOK_PREFIX = {
    "question_to_viewer": ("narrator", "What would YOU do in this situation?", "curious", "zoom_in", "whoosh"),
    "countdown": ("narrator", "Three... two... one... everything goes wrong.", "dramatic", "shake", "boom"),
    "fake_out_calm": ("narrator", "Just a normal, peaceful day in Roblox.", "calm", "still", "none"),
}

SYSTEM_PROMPT = """You write scripts for a funny animated YouTube Shorts channel of 3D blocky Roblox-style characters.
Style: chaotic, fast-paced, hilarious, like popular Roblox story animations. Each shot is one line of dialogue.
STRICT HALAL RULES (never break them): no romance, dating, crushes or flirting; no profanity, insults beyond "noob";
no alcohol, drugs or smoking; no gambling, betting, lotteries or casinos; no music, songs, singing or dancing; no
magic, spells, witches, ghosts, demons, zodiac or luck charms; no weapons, killing, blood or death (slapstick only:
slips, bonks, bouncing); no pork; nobody mocks religion; all characters are fully and modestly clothed; scammers and
bullies always learn a lesson or get harmless instant karma.
Return ONLY JSON: {"title": max 60 chars, "logline": one sentence, "hook": the first line,
"characters": [{"id": short id, "name": display name, "look": visual description of a blocky avatar in modest
long-sleeved clothing, "voice": one of kid|teen|deep|sly|calm|narrator}],
"scenes": [{"setting": visual description, "shots": [{"char": character id, "line": max 16 words, "emotion": one word,
"action": still|zoom_in|shake|bounce|pan, "sfx": boom|bonk|oof|whoosh|gasp|applause|none,
"visual": what the character is doing in this shot}]}]}
Total shots between 8 and MAX_SHOTS. Total spoken length 25-55 seconds. The first shot must hook in under 2 seconds."""


def _ask_llm(prompt, rules):
    s = rules.get("studio", {})
    provider = s.get("llm_provider", "auto")
    system = SYSTEM_PROMPT.replace("MAX_SHOTS", str(int(s.get("max_shots", 12))))
    errors = []
    key = get_setting("groq_api_key")
    if key and provider in ("auto", "groq"):
        try:
            r = requests.post("https://api.groq.com/openai/v1/chat/completions", timeout=90,
                              headers={"Authorization": f"Bearer {key}"},
                              json={"model": rules["prompt"].get("groq_model", "llama-3.3-70b-versatile"),
                                    "temperature": 0.9, "response_format": {"type": "json_object"},
                                    "messages": [{"role": "system", "content": system},
                                                 {"role": "user", "content": prompt}]})
            r.raise_for_status()
            return json.loads(r.json()["choices"][0]["message"]["content"]), "groq"
        except Exception as exc:
            errors.append(f"groq: {exc}")
    key = get_setting("gemini_api_key")
    if key and provider in ("auto", "gemini"):
        try:
            model = rules["prompt"].get("gemini_model", "gemini-2.5-flash")
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                              timeout=90, headers={"x-goog-api-key": key},
                              json={"systemInstruction": {"parts": [{"text": system}]},
                                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                                    "generationConfig": {"temperature": 0.9, "responseMimeType": "application/json"}})
            r.raise_for_status()
            parts = r.json()["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts)
            m = re.search(r"\{.*\}", text, re.S)
            return json.loads(m.group(0) if m else text), "gemini"
        except Exception as exc:
            errors.append(f"gemini: {exc}")
    raise RuntimeError("; ".join(errors) or "no free LLM key configured")


def normalise(script, max_shots):
    """Clamp an LLM script to the schema; raises ValueError if it is unusable."""
    chars = {}
    for c in script.get("characters") or []:
        cid = re.sub(r"[^a-z0-9_]", "", str(c.get("id") or c.get("name") or "").lower())[:20]
        if not cid:
            continue
        voice = c.get("voice") if c.get("voice") in VOICE_KEYS else "teen"
        chars[cid] = {"id": cid, "name": str(c.get("name") or cid)[:30], "look": str(c.get("look") or "")[:300],
                      "voice": voice}
    chars.setdefault("narrator", {"id": "narrator", **CHARACTERS["narrator"]})
    scenes, total = [], 0
    for sc in script.get("scenes") or []:
        shots = []
        for sh in sc.get("shots") or []:
            cid = re.sub(r"[^a-z0-9_]", "", str(sh.get("char") or "").lower())[:20]
            line = re.sub(r"\s+", " ", str(sh.get("line") or "")).strip()
            if not line or total >= max_shots:
                continue
            if cid not in chars:
                cid = "narrator"
            words = line.split()
            if len(words) > 22:
                line = " ".join(words[:22])
            shots.append({"char": cid, "line": line, "emotion": str(sh.get("emotion") or "neutral")[:20],
                          "action": sh.get("action") if sh.get("action") in ACTIONS else "still",
                          "sfx": sh.get("sfx") if sh.get("sfx") in SFX else "none",
                          "visual": str(sh.get("visual") or "")[:200]})
            total += 1
        if shots:
            scenes.append({"setting": str(sc.get("setting") or "a colourful Roblox world")[:300], "shots": shots})
    if total < 5:
        raise ValueError("script has fewer than 5 usable shots")
    return {"title": str(script.get("title") or "Roblox Story")[:70], "logline": str(script.get("logline") or "")[:200],
            "hook": scenes[0]["shots"][0]["line"], "characters": list(chars.values()), "scenes": scenes}


def builtin_script(sub, rng, max_shots=12):
    """Offline writer: arrange the sub-niche's beats by its micro-variables."""
    v = sub.get("variables", {})
    root = sub.get("template") or sub["id"]
    b = BEATS.get(root) or BEATS["noob-vs-pro-twist"]
    hook = list(b["hook"])
    if v.get("hook_style") in HOOK_PREFIX and v.get("hook_style") != "fake_out_calm":
        hook = [HOOK_PREFIX[v["hook_style"]]] + hook
    elif v.get("hook_style") == "fake_out_calm":
        hook = [HOOK_PREFIX["fake_out_calm"]] + hook
    setup = list(b["setup"])
    esc = list(b["escalation"])
    speed = v.get("escalation_speed", "medium")
    if speed == "slow_burn":
        esc = esc[:2]
    elif speed == "instant_chaos":
        setup = setup[:1]
        esc = [(c, l, e, "shake" if a == "still" else a, s if s != "none" else "bonk") for c, l, e, a, s in esc]
    twist = list(b["twist"])
    ending = list(b["endings"].get(v.get("ending")) or next(iter(b["endings"].values())))
    timing = v.get("twist_timing", "middle")
    if timing == "early":
        body = hook + twist + setup + esc + ending
    elif timing == "last_3_seconds":
        body = hook + setup + esc + twist + ending[-1:]
    else:
        half = max(1, len(esc) // 2)
        body = hook + setup + esc[:half] + twist + esc[half:] + ending
    while len(body) > max_shots:
        drop = next((i for i in range(len(body) - 2, 0, -1) if body[i] in esc), len(body) - 2)
        body.pop(drop)
    cast_ids = set(b["cast"]) | {c for c, *_r in body}
    chars = [{"id": c, **CHARACTERS[c]} for c in sorted(cast_ids) if c in CHARACTERS]
    shots = [{"char": c, "line": line, "emotion": emo, "action": act, "sfx": sfx,
              "visual": f"{CHARACTERS[c]['name']} looks {emo}" if c != "narrator" else "wide establishing view"}
             for c, line, emo, act, sfx in body]
    title = b["title"] if rng.random() < 0.5 else f"{b['title']} 😂"
    return {"title": title, "logline": sub.get("premise", ""), "hook": shots[0]["line"], "characters": chars,
            "scenes": [{"setting": sub.get("setting", "a colourful Roblox world"), "shots": shots}]}


def write(sub, rules, rng=None, extra_prompt=""):
    """Return (script, provider, problems_fixed)."""
    rng = rng or random.Random()
    s = rules.get("studio", {})
    max_shots = int(s.get("max_shots", 12))
    v = sub.get("variables", {})
    prompt = (f"Sub-niche: {sub['name']}\nPremise: {sub.get('premise', '')}\nSetting: {sub.get('setting', '')}\n"
              f"Micro-variables (follow them exactly): {json.dumps(v)}\n"
              f"- hook_style tells how the first line grabs attention\n- escalation_speed tells how fast chaos grows\n"
              f"- twist_timing tells where the twist lands\n- voice_energy tells how intense the delivery is\n"
              f"- ending tells how the story pays off\nMake it genuinely funny with a surprising twist. "
              f"Variation seed: {rng.randint(1, 10 ** 6)}. {extra_prompt}")
    feedback = ""
    for attempt in range(3):
        try:
            raw, provider = _ask_llm(prompt + feedback, rules)
            script = normalise(raw, max_shots)
        except Exception as exc:
            log.info("LLM script unavailable (%s); using the built-in writer", str(exc)[:200])
            break
        problems = halal_text.check_script(script, rules)
        if not problems:
            return script, provider, attempt
        feedback = ("\nYour previous script broke the Halal rules: " + "; ".join(problems[:6]) +
                    ". Write a new script without any of that.")
        log.warning("script rejected by the Halal text check: %s", problems[:6])
    script = builtin_script(sub, rng, max_shots)
    problems = halal_text.check_script(script, rules)
    if problems:
        raise RuntimeError(f"built-in script failed the Halal check: {problems}")
    return script, "builtin", 0
