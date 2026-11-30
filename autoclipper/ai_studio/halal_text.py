"""Halal check for AI-written scripts, titles and image prompts (before anything is generated or posted).

Two layers:
  1. the same strict whole-word profanity/blasphemy blocklist used for stream audio (halal_gatekeeper.find_mutes)
  2. banned topics for this channel: romance, alcohol/drugs/smoking, gambling, music/singing/dancing, magic/occult,
     weapons/killing/gore, pork, immodest clothing.
"""
import re

BANNED_TOPICS = {
    "romance": r"girl ?friend|boy ?friend|dating|go on a date|kiss(?:es|ed|ing)?|crush on|romance|romantic|"
               r"in love|love you|marry|married|wedding|flirt\w*|valentine",
    "alcohol_drugs": r"alcohol|beer|wine|vodka|whisk(?:e)?y|drunk|bar ?tender|cocktail|smok(?:e|es|ing)|vap(?:e|ing)|"
                     r"cigarette|weed|drugs?",
    "gambling": r"casino|gambl\w*|bet(?:s|ting)?|wager|lottery|jackpot|slot machine|poker|roulette|spin the wheel for",
    "music": r"music|song|songs|sing|sings|singing|sang|dance|dances|dancing|dj|concert|rap(?:s|ping)?|beat drop|"
             r"guitar|drum|drums|piano|karaoke|disco",
    "occult": r"magic|magical|spell|spells|witch\w*|wizard\w*|curse[ds]?|demon\w*|devil\w*|satan\w*|ghosts?|"
              r"zodiac|horoscope|tarot|lucky charm|fortune teller|idol|worship\w*|pray to|god of|summon\w*|ritual",
    "violence": r"guns?|knife|knives|swords?|kill\w*|murder\w*|blood\w*|dead|die|dies|dying|death|stab\w*|shoot\w*|"
                r"bomb\w*",
    "pork": r"pork|ham sandwich|pig meat|bacon(?![ -]?hair)",
    "immodest": r"bikini|swimsuit|swim ?wear|lingerie|underwear|shirtless|crop top|naked|nude",
}
_RX = {k: re.compile(r"\b(?:" + v + r")\b", re.I) for k, v in BANNED_TOPICS.items()}

# Positive wording only: diffusion models tend to draw what a prompt names, even after "no".
IMAGE_SAFETY = ("wholesome family-friendly kids cartoon, every character fully clothed in modest loose long-sleeved "
                "clothing and long trousers, clean simple background objects, plain surfaces without lettering")


def check_text(text, rules):
    """Return a list of problems (empty = OK)."""
    from halal_gatekeeper import find_mutes

    problems = []
    t = str(text or "")
    for name, rx in _RX.items():
        m = rx.search(t.replace("Bacon Hair", "bacon hair"))
        if m:
            problems.append(f"{name}: '{m.group(0)}'")
    words = [{"w": w, "s": i, "e": i + 0.4, "p": 1.0} for i, w in enumerate(re.split(r"\s+", t)) if w]
    for hit in find_mutes(words, rules):
        problems.append(f"profanity: '{hit.get('term')}'")
    return problems


def check_script(script, rules):
    parts = [script.get("title", ""), script.get("logline", "")]
    for c in script.get("characters", []):
        parts += [c.get("name", ""), c.get("look", "")]
    for sc in script.get("scenes", []):
        parts.append(sc.get("setting", ""))
        for sh in sc.get("shots", []):
            parts.append(sh.get("line", ""))
            parts.append(sh.get("visual", ""))
    return check_text("\n".join(parts), rules)
