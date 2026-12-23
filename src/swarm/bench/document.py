"""The `document` task: a guide to be written from folders of dated logs, where later logs overrule earlier ones."""

import random
from datetime import date, timedelta

from .tasks import Task, names

FIRST = ["Harbor", "Granite", "Willow", "Copper", "Northern", "Quiet", "Amber", "Cinder", "Lantern", "Marsh", "Slate", "Birch"]  # fmt: skip
KIND = ["Pump", "Mill", "Relay", "Depot", "Kiln", "Gate", "Mast", "Vault", "Forge", "Dock", "Lock", "Weir"]
PEOPLE = [
    "Ilsa Moen",
    "Tomas Reyes",
    "Aiko Tanabe",
    "Priya Nair",
    "Oskar Lind",
    "Mara Quinn",
    "Ewan Frost",
    "Lena Voss",
]
PARTS = [
    "intake valve",
    "main bearing",
    "control panel",
    "cable run",
    "gantry",
    "drain line",
    "side door",
    "water tank",
]
WEATHER = ["fog", "steady rain", "dry wind", "light frost", "bright sun", "low cloud", "heavy dew"]
THINGS = ["grease drums", "spare fuses", "gasket sets", "paint tins", "lamp bulbs", "rope coils"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
FILLER = [  # no digits: the only numbers in a log are its facts
    "The morning round found the {part} in good order, and {wx} did not slow the crew.",
    "A delivery of {thing} arrived on {day} and was counted twice before anyone signed for it.",
    "The inspector walked the site after lunch, checked the {part}, and left a short note on the board.",
    "Two volunteers repainted the fence near the {part} while {wx} kept the dust down.",
    "On {day} the crew cleared a small blockage near the {part} and logged the time it took.",
    "The kettle in the hut broke again, so tea was made on the stove beside the {part}.",
    "A visiting engineer asked about the {part}, took photographs, and promised to send a copy of his report.",
    "Stores were checked against the list; the {thing} were all present and shelved by size.",
    "By {day} the {wx} had passed, and the yard was swept before the evening shift came on.",
    "The night watch reported nothing unusual apart from a fox that kept visiting the {part}.",
    "A small repair to the {part} was finished on {day}, and the crew tested it twice before closing up.",
    "The log book was copied out neatly for the archive, and the old pages were tied with string.",
]


def _filler(rng: random.Random) -> str:
    return rng.choice(FILLER).format(
        part=rng.choice(PARTS), wx=rng.choice(WEATHER), thing=rng.choice(THINGS), day=rng.choice(DAYS)
    )


def _log(rng: random.Random, when: date, facts: list[str], words: int = 250) -> str:
    sentences = [_filler(rng) for _ in range(words // 18)]
    for fact in facts:
        sentences.insert(rng.randint(0, len(sentences)), fact)
    return f"# Log {when.isoformat()}\n\n" + " ".join(sentences) + "\n"


def _fresh(rng: random.Random, taken: set[int]) -> int:
    value = rng.randint(100, 999)
    while value in taken:
        value = rng.randint(100, 999)
    taken.add(value)
    return value


def generate(seed: int, size: int = 1) -> Task:
    rng = random.Random(seed)
    titles = names(rng, FIRST, KIND, 12 * size - 2, " ")
    slugs = [t.lower().replace(" ", "-") for t in titles]
    current = {s: rng.randint(100, 999) for s in slugs}  # the latest rating
    years = {s: rng.randint(1990, 2024) for s in slugs}
    trio = slugs[:3]
    total = sum(current[s] for s in trio)
    allowed = {str(v) for v in [*current.values(), *years.values(), total]}
    taken = {*current.values(), total}  # a superseded figure or a rumour must never be an allowed number
    sections, notes = {}, {}
    for title, slug in zip(titles, slugs, strict=True):
        old, rumour = _fresh(rng, taken), _fresh(rng, taken)
        first, second = rng.sample(PEOPLE, 2)
        at = {i: [] for i in range(6)}
        at[0].append(f"The {title} is rated at {old} units per hour at full load.")
        at[2].append(f"Rated output is unchanged at {old} units per hour.")
        at[rng.choice([0, 1, 2])].append(f"The {title} was commissioned in {years[slug]}.")
        at[1].append(f"{first} is the keeper of the {title} and signs every round.")
        at[rng.choice([3, 4])].append(f"Handover: {second} takes over as keeper of the {title} from {first}.")
        at[rng.choice([4, 5])].append(
            f"Re-rated after the overhaul: the {title} now handles {current[slug]} units per hour at full load."
        )
        at[rng.randint(0, 5)].append(
            f"Unverified rumour from the canteen, do not repeat: it once handled {rumour} units per hour."
        )
        when = date(2025, 1, 6) + timedelta(days=rng.randint(0, 120))
        for i in range(6):
            notes[f"notes/{slug}/{when.isoformat()}.md"] = _log(rng, when, at[i])
            when += timedelta(days=rng.randint(5, 12))
        sections[slug] = {"title": title, "facts": [str(current[slug]), str(years[slug]), second]}
    sections["totals"] = {"title": "Totals", "facts": [str(total)]}
    parts = [
        {
            "title": f"Write guide/{slug}.md",
            "body": f"Read every log in notes/{slug}/ and write guide/{slug}.md: a first line '# {sections[slug]['title']}', "
            "then its current capacity (the latest dated statement wins), the year it was commissioned and who "
            "keeps it now. Use only what the notes say.",
            "deps": [],
        }
        for slug in slugs
    ]
    names_ = ", ".join(sections[s]["title"] for s in trio)
    parts.append({
        "title": "Write guide/totals.md",
        "body": f"Write guide/totals.md: a first line '# Totals', then the combined current capacity of {names_}, "
        "taken from their finished sections.",
        "deps": [1, 2, 3],
    })  # fmt: skip
    parts.append({
        "title": "Write guide/index.md",
        "body": "Write guide/index.md: a list linking every section and the totals page, as [Title](slug.md).",
        "deps": list(range(1, len(parts) + 1)),
    })  # fmt: skip
    reference = {
        f"guide/{slug}.md": f"# {s['title']}\n\n"
        + (f"Capacity {s['facts'][0]}, commissioned {s['facts'][1]}, kept by {s['facts'][2]}.\n" if slug != "totals"
           else f"Combined capacity: {total}.\n")
        for slug, s in sections.items()
    }  # fmt: skip
    reference["guide/index.md"] = "".join(f"- [{s['title']}]({slug}.md)\n" for slug, s in sections.items())
    return Task(
        name="document",
        goal="Write a guide to the installations in notes/ as the pages of guide/. Each task is one page. "
        "State only what the notes say.",
        files={
            "README.md": "Source notes are in notes/<installation>/, a folder of dated logs each. The guide goes in "
            "guide/, one page per task.\n",
            **notes,
        },
        parts=parts,
        expected={"sections": sections, "allowed": sorted(allowed)},
        reference=reference,
    )
