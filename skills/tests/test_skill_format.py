"""The skill is a valid Agent Skill: frontmatter, size, license, and links."""

import re
from pathlib import Path

import yaml
from support import SKILLS

SKILL_DIR = SKILLS / "viztracer"
NAME_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def frontmatter(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "---", "SKILL.md must start with frontmatter"
    end = lines.index("---", 1)  # ValueError if the closing fence is missing
    return yaml.safe_load("\n".join(lines[1:end]))


def markdown_files():
    return sorted(path for path in SKILLS.rglob("*.md"))


def test_exactly_one_skill_file_in_the_tree():
    assert [path.relative_to(SKILLS) for path in SKILLS.rglob("SKILL.md")] == [
        Path("viztracer/SKILL.md")
    ]


def test_frontmatter_matches_the_agent_skills_standard():
    fields = frontmatter(SKILL_DIR / "SKILL.md")
    assert fields["name"] == SKILL_DIR.name
    assert NAME_PATTERN.match(fields["name"]) and len(fields["name"]) <= 64
    assert 1 <= len(fields["description"]) <= 1024
    assert fields["license"] == "Apache-2.0"
    assert 1 <= len(fields["compatibility"]) <= 500
    assert re.fullmatch(r"[0-9a-f]{40}", fields["metadata"]["perfetto-skill-commit"])


def test_skill_body_stays_short_enough_to_load():
    assert len((SKILL_DIR / "SKILL.md").read_text(encoding="utf-8").splitlines()) < 500


def test_license_and_attribution_ship_with_the_skill():
    assert (
        (SKILL_DIR / "LICENSE.txt")
        .read_text(encoding="utf-8")
        .startswith("                                 Apache License")
    )
    notice = (SKILL_DIR / "NOTICE.md").read_text(encoding="utf-8")
    assert "c08bce1177386ac10290c1715df522d2528f3000" in notice


def test_relative_links_resolve_inside_the_skill():
    for path in markdown_files():
        if SKILL_DIR not in path.parents and path.parent != SKILLS:
            continue
        for target in LINK.findall(path.read_text(encoding="utf-8")):
            if "://" in target or target.startswith(("mailto:", "#")):
                continue
            resolved = (path.parent / target.split("#", 1)[0]).resolve()
            assert resolved.exists(), (
                f"{path.relative_to(SKILLS)} links to missing {target}"
            )
            if SKILL_DIR in path.parents:
                assert SKILL_DIR in resolved.parents or resolved == SKILL_DIR, (
                    f"{path.relative_to(SKILLS)} links outside the installed skill: {target}"
                )
