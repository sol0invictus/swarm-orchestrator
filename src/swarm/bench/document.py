"""The `document` task: a guide to be written from a folder of source notes."""

import random

from .tasks import Task

FIRST = ["Harbor", "Granite", "Willow", "Copper", "Northern", "Quiet", "Amber", "Cinder", "Lantern", "Marsh"]
KIND = ["Pump", "Mill", "Relay", "Depot", "Kiln", "Gate", "Mast", "Vault", "Forge", "Dock"]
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


def _slug(title: str) -> str:
    return title.lower().replace(" ", "-")


def generate(seed: int) -> Task:
    rng = random.Random(seed)
    titles = [f"{a} {k}" for a, k in zip(rng.sample(FIRST, 10), rng.sample(KIND, 10), strict=True)]
    sections, notes, allowed = {}, {}, set()
    capacity = {}
    for title in titles:
        slug = _slug(title)
        capacity[slug] = rng.randint(100, 999)
        year, person, rumour = rng.randint(1990, 2024), rng.choice(PEOPLE), rng.randint(100, 999)
        while rumour == capacity[slug]:
            rumour = rng.randint(100, 999)
        facts = [str(capacity[slug]), str(year), person]
        allowed |= {str(capacity[slug]), str(year)}
        sections[slug] = {"title": title, "facts": facts}
        notes[f"notes/{slug}.md"] = (
            f"# Field notes: {title}\n\nThe {title} handles {capacity[slug]} units per hour at full load. "
            f"It was commissioned in {year} and has been looked after by {person} since then.\n\n"
            f"Unverified rumour from the canteen, do not repeat: it once handled {rumour} units per hour.\n"
        )
    trio = list(capacity)[:3]
    total = sum(capacity[s] for s in trio)
    allowed.add(str(total))
    sections["totals"] = {"title": "Totals", "facts": [str(total)]}
    section_parts = [
        {
            "title": f"Write guide/{slug}.md",
            "body": f"Read notes/{slug}.md and write guide/{slug}.md: a first line '# {sections[slug]['title']}', then "
            "its capacity, the year it was commissioned and who looks after it. Use only what the notes say.",
            "deps": [],
        }
        for slug in list(capacity)
    ]
    names = ", ".join(sections[s]["title"] for s in trio)
    totals = {
        "title": "Write guide/totals.md",
        "body": f"Write guide/totals.md: a first line '# Totals', then the combined capacity of {names}, taken "
        "from their finished sections.",
        "deps": [1, 2, 3],
    }
    index = {
        "title": "Write guide/index.md",
        "body": "Write guide/index.md: a list linking every section and the totals page, as [Title](slug.md).",
        "deps": list(range(1, 12)),
    }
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
            "README.md": "Source notes are in notes/. The guide goes in guide/, one page per task.\n",
            **notes,
        },
        parts=[*section_parts, totals, index],
        expected={"sections": sections, "allowed": sorted(allowed)},
        reference=reference,
    )
