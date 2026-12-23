#!/usr/bin/env python3
"""Keep the English site (content.en/) in step with the German one (content/).

Every page in content/ — the posts and the standalone pages — has its English
version at the same path under content.en/; Hugo pairs the two by that path.
This script:

1. Syncs the front matter that isn't text (date, author, album, featured,
   draft, comments, ...) from each German page to its translation, so a new
   featured photo or a post going live needs no model call. `countries` is
   mapped through data/iso3166.yaml ("Südkorea" -> "South Korea"); `aliases`
   is dropped, since the old WordPress URLs only ever existed in German.
2. Translates pages that have no translation yet, or whose German text
   (title, subtitle, description, categories, body) changed since — each
   translation records a hash of the text it was made from in
   `translated_from`. Drafts are left alone until they are published.
3. Validates each answer (headings, shortcodes, URLs and the dates in the
   headings must survive unchanged; the length must be plausible) and gives
   the model one retry with the errors.

A translation is only overwritten while it says `machine_translated: true`.
After editing one by hand, set that to false: the script then reports it as
stale when the German changes, but leaves it to you.

Usage:
  python3 scripts/translate-posts.py              sync, translate what's missing or stale
  python3 scripts/translate-posts.py --check      report only, call nothing (exit 1 if
                                                  anything needs doing)
  python3 scripts/translate-posts.py --redo 83-   retranslate pages whose path contains "83-"
  python3 scripts/translate-posts.py --stamp FILE accept content.en/FILE as the translation
                                                  of the current German text (after a typo
                                                  fix in German, or a hand-made translation)

The model is configured like scripts/route-to-yaml.py's, whose client this
borrows: LLM_BASE_URL, LLM_MODEL, LLM_API_KEY (and LLM_JSON_MODE). Exit
status 2 means a translation is needed but those aren't set. Standard
library only.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT, "content")
DST_DIR = os.path.join(ROOT, "content.en")
ISO_YAML = os.path.join(ROOT, "data", "iso3166.yaml")

# Front matter keys whose values are text to translate. Everything else is
# copied from the German page, except DROP; `countries` is mapped.
TEXT_KEYS = ["title", "subtitle", "description"]
LIST_KEYS = ["categories"]
DROP = {"aliases", "machine_translated", "translated_from"}

PROMPT = """You translate pages of a German travel blog ("Crocs around the world", \
written by Kerstin and Sven while travelling) into English for the blog's English \
edition. Readers are friends, family and strangers who don't speak German.

- Translate everything, faithfully and completely: don't summarise, shorten, add or \
explain. Keep the authors' casual, personal tone, their humour and their first-person \
voice, and their sentence fragments and note-style lists where they use them. Write \
natural English with British spelling.
- Keep the Markdown exactly as it is: headings, lists, bold and italics, blank lines \
and line breaks, links (translate the link text, never the URL), images, emoji. Hugo \
shortcodes like {{< route-map >}} stay verbatim.
- Headings and list lines often start with dates like "11.-14.09.2022" or \
"03.11.26 - 04.11.26": keep every date and number in headings exactly as written \
(day.month.year), and translate only the words around them.
- Place names: use the usual English name where there is one (München -> Munich, \
Tokio -> Tokyo, Mexiko-Stadt -> Mexico City, Kolumbien -> Colombia), otherwise keep \
them as written. Keep names of people, hostels, restaurants, dishes and tours, and \
words the authors wrote in Spanish, Portuguese, English or another language, as they are.
- Keep prices, currencies and units as written.
- The title keeps any prefix like "#12 - " or "#B09 - " unchanged.
- categories: the same list in the same order, each in its English form (country \
and place names as above; anything else translated).
- subtitle and description: translate them; leave them empty if they are empty.

Answer with JSON: {"title": ..., "subtitle": ..., "description": ..., \
"categories": [...], "body": ...}, where body is the translated Markdown."""

SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "subtitle": {"type": "string"},
        "description": {"type": "string"},
        "categories": {"type": "array", "items": {"type": "string"}},
        "body": {"type": "string"},
    },
    "required": ["title", "subtitle", "description", "categories", "body"],
    "additionalProperties": False,
}


def load_route_script():
    """route-to-yaml.py's LLM client and scalar parser, to not keep two copies."""
    sys.dont_write_bytecode = True       # no scripts/__pycache__ in the repo
    path = os.path.join(ROOT, "scripts", "route-to-yaml.py")
    spec = importlib.util.spec_from_file_location("route_to_yaml", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rt = load_route_script()


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

class Page:
    """A Markdown file split into front matter entries and body.

    The front matter is kept as (key, raw lines) pairs, in order, so values
    that are copied keep their exact formatting. Comment lines are dropped.
    """

    def __init__(self, path):
        self.path = path
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if not text.startswith("---\n"):
            raise ValueError(f"{path}: no front matter")
        head, sep, body = text[4:].partition("\n---\n")
        if not sep:
            raise ValueError(f"{path}: front matter isn't closed")
        self.entries = []
        for line in head.split("\n"):
            m = re.match(r"^([A-Za-z_][\w-]*):(.*)$", line)
            if m:
                self.entries.append([m.group(1), [line]])
            elif line.lstrip().startswith("#") or not line.strip():
                continue
            elif self.entries:
                self.entries[-1][1].append(line)
            else:
                raise ValueError(f"{path}: can't read front matter line {line!r}")
        self.body = body

    def raw(self, key):
        for k, lines in self.entries:
            if k == key:
                return "\n".join(lines)
        return None

    def get(self, key):
        """The value of a one-line scalar or flow-list key, or None."""
        raw = self.raw(key)
        if raw is None:
            return None
        value = raw.split(":", 1)[1]
        if "\n" in value:        # a block list
            return [rt.parse_scalar(l.strip()[1:]) for l in value.split("\n")[1:]
                    if l.strip().startswith("-")]
        return rt.parse_scalar(value)


def is_draft(page):
    return page.get("draft") is True


def source_hash(page):
    """Hash of everything in a German page that gets translated."""
    parts = [page.raw(k) or "" for k in TEXT_KEYS + LIST_KEYS] + [page.body.strip()]
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]


def load_countries():
    """German country name (lower case) -> first English name."""
    out = {}
    with open(ISO_YAML, encoding="utf-8") as f:
        for line in f:
            m = re.match(r'^"[a-z]{2}": \{.*de: (\[[^\]]*\]), en: (\[[^\]]*\])\}$', line.strip())
            if m:
                en = json.loads(m.group(2))
                for de in json.loads(m.group(1)):
                    out[de.lower()] = en[0]
    return out


def yaml_str(s):
    return json.dumps(s, ensure_ascii=False)


def build(src, text, countries, stamp):
    """The English file: German front matter with the translated text in it.

    text holds the translated title/subtitle/description/categories and body.
    """
    lines = []
    for key, raw in src.entries:
        if key in DROP:
            continue
        if key in TEXT_KEYS:
            if text.get(key):
                lines.append(f"{key}: {yaml_str(text[key])}")
        elif key in LIST_KEYS:
            lines.append(f"{key}: {yaml_str(text.get(key) or [])}")
        elif key == "countries":
            names = []
            for name in src.get("countries") or []:
                en = countries.get(str(name).lower())
                if not en:
                    raise ValueError(f"{os.path.relpath(src.path, ROOT)}: country {name!r} has no "
                                     "English name in data/iso3166.yaml; add it to that country's `de` list")
                names.append(en)
            lines.append(f"countries: {yaml_str(names)}")
        else:
            lines.extend(raw)
    lines.append("machine_translated: " + ("true" if stamp["machine"] else "false"))
    lines.append(f"translated_from: {yaml_str(stamp['hash'])}")
    return "---\n" + "\n".join(lines) + "\n---\n\n" + text["body"].strip() + "\n"


def text_of(page):
    """The translatable text of a page, as the model receives and returns it."""
    out = {k: page.get(k) or "" for k in TEXT_KEYS}
    out["categories"] = [str(c) for c in page.get("categories") or []]
    out["body"] = page.body.strip()
    return out


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

SHORTCODE = re.compile(r"\{\{[<%].*?[>%]\}\}")
URL = re.compile(r"\]\(([^)\s]+)")
HEADING = re.compile(r"^#{1,6}\s", re.M)


def localize_links(body):
    """Links to this site's own pages point at their English versions."""
    return re.sub(r"\]\(/(?!en/)", "](/en/", body)


def check(de, en):
    """Problems with en (translated text) as a translation of de; [] if none."""
    errors = []
    if not en["title"].strip():
        errors.append("title is empty")
    m = re.match(r"^(#\S+\s+-\s+)", de["title"])
    if m and not en["title"].startswith(m.group(1)):
        errors.append(f"title must keep the prefix {m.group(1)!r}")
    if len(en["categories"]) != len(de["categories"]):
        errors.append(f"categories: {len(de['categories'])} expected, got {len(en['categories'])}")
    for key in ("subtitle", "description"):
        if bool(de[key]) != bool(en[key].strip()):
            errors.append(f"{key} must be {'translated' if de[key] else 'empty'}")
    b_de, b_en = de["body"], en["body"]
    if sorted(SHORTCODE.findall(b_de)) != sorted(SHORTCODE.findall(b_en)):
        errors.append("shortcodes ({{< ... >}}) must be kept exactly: " + ", ".join(SHORTCODE.findall(b_de)))
    urls_de = sorted(localize_links("](" + u)[2:] for u in URL.findall(b_de))
    if urls_de != sorted(URL.findall(b_en)):
        errors.append("link and image URLs must be kept exactly: " + ", ".join(sorted(URL.findall(b_de))))
    h_de = [l for l in b_de.split("\n") if HEADING.match(l)]
    h_en = [l for l in b_en.split("\n") if HEADING.match(l)]
    if len(h_de) != len(h_en):
        errors.append(f"{len(h_de)} headings expected, got {len(h_en)}")
    else:
        for a, b in zip(h_de, h_en):
            if re.findall(r"\d+", a) != re.findall(r"\d+", b) or a.split()[0] != b.split()[0]:
                errors.append(f"heading {a!r} must keep its level, dates and numbers (got {b!r})")
    if len(b_de) > 300 and not 0.6 <= len(b_en) / len(b_de) <= 1.6:
        errors.append(f"body is {len(b_en)} characters for {len(b_de)} in German: "
                      "translate all of it, nothing more")
    return errors


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def pages():
    for dirpath, _, files in os.walk(SRC_DIR):
        for name in sorted(files):
            if name.endswith(".md"):
                rel = os.path.relpath(os.path.join(dirpath, name), SRC_DIR)
                yield rel, os.path.join(SRC_DIR, rel), os.path.join(DST_DIR, rel)


def translate(src):
    de = text_of(src)

    def validate(data):
        data = {k: data.get(k) for k in SCHEMA["required"]}
        if not isinstance(data["body"], str) or not isinstance(data["categories"], list):
            return ["body must be a string and categories a list"]
        data["body"] = localize_links(data["body"])
        return check(de, {k: v if v is not None else "" for k, v in data.items()})

    answer = rt.ask(PROMPT, json.dumps(de, ensure_ascii=False, indent=1), SCHEMA, "translation", validate)
    answer["body"] = localize_links(answer["body"])
    return answer


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="only report what needs doing (exit 1 if anything)")
    ap.add_argument("--redo", action="append", default=[], metavar="TEXT",
                    help="retranslate pages whose path contains TEXT (repeatable)")
    ap.add_argument("--stamp", action="append", default=[], metavar="FILE",
                    help="accept this translation as current (path under content.en/, repeatable)")
    args = ap.parse_args()

    countries = load_countries()
    stamp = {os.path.normpath(os.path.relpath(os.path.abspath(p), DST_DIR)) if os.path.isabs(p) or p.startswith("content.en")
             else os.path.normpath(p) for p in args.stamp}
    have_llm = all(os.environ.get(v) for v in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY"))

    todo, failed, synced, notes = 0, 0, 0, []
    seen = set()
    for rel, src_path, dst_path in pages():
        seen.add(rel)
        if args.stamp and rel not in stamp:
            continue             # --stamp does nothing else
        src = Page(src_path)
        h = source_hash(src)
        dst = Page(dst_path) if os.path.exists(dst_path) else None

        if rel in stamp:
            if not dst:
                notes.append(f"error: {rel}: nothing to stamp, content.en/{rel} doesn't exist")
                failed += 1
                continue
            stamp.discard(rel)
            en = text_of(dst)
            problems = check(text_of(src), {**en, "body": localize_links(en["body"])})
            for p in problems:
                notes.append(f"warning: {rel}: {p}")
            en["body"] = localize_links(en["body"])
            machine = dst.get("machine_translated") is not False
            out = build(src, en, countries, {"hash": h, "machine": machine})
            if not args.check:
                with open(dst_path, "w", encoding="utf-8") as f:
                    f.write(out)
            print(f"stamped   {rel}")
            continue

        if dst is None and is_draft(src):
            continue
        machine = dst is None or dst.get("machine_translated") is True
        stale = dst is None or dst.get("translated_from") != h or any(t in rel for t in args.redo)

        if stale and not machine:
            notes.append(f"stale:    {rel} changed in German, but its translation was edited by hand "
                         "(machine_translated: false); update it and run --stamp " + rel)
            stale = False
        if stale and is_draft(src):
            stale = False        # wait until it's published

        if stale:
            todo += 1
            what = "missing" if dst is None else "stale"
            if args.check:
                print(f"{what:9} {rel}")
                continue
            if not have_llm:
                print(f"{what:9} {rel} (LLM_* not set)")
                continue
            print(f"translate {rel} ({what})", flush=True)
            try:
                text = translate(src)
                out = build(src, text, countries, {"hash": h, "machine": True})
            except (rt.LLMError, ValueError) as e:
                notes.append(f"error: {rel}: {e}")
                failed += 1
                continue
        else:
            if dst is None:
                continue
            # Sync the rest of the front matter; the text stays as it is.
            try:
                out = build(src, text_of(dst), countries,
                            {"hash": dst.get("translated_from") or "", "machine": machine})
            except ValueError as e:
                notes.append(f"error: {e}")
                failed += 1
                continue
            with open(dst_path, encoding="utf-8") as f:
                if f.read() == out:
                    continue
            synced += 1
            if args.check:
                print(f"sync      {rel} (front matter differs from the German)")
                continue
            print(f"synced    {rel}")

        os.makedirs(os.path.dirname(dst_path), exist_ok=True)
        with open(dst_path, "w", encoding="utf-8") as f:
            f.write(out)

    for rel in sorted(stamp):
        notes.append(f"error: --stamp {rel}: no German page content/{rel}")
        failed += 1
    if os.path.isdir(DST_DIR):
        for dirpath, _, files in os.walk(DST_DIR):
            for name in files:
                rel = os.path.relpath(os.path.join(dirpath, name), DST_DIR)
                if name.endswith(".md") and rel not in seen:
                    notes.append(f"orphan:   content.en/{rel} has no German page; delete it if that was renamed")

    for n in notes:
        print(n, file=sys.stderr)
    if failed:
        return 1
    if todo and not have_llm and not args.check:
        print("LLM_BASE_URL, LLM_MODEL and LLM_API_KEY must be set to translate.", file=sys.stderr)
        return 2
    if args.check and (todo or synced):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
