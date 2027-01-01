from __future__ import annotations

import json
import sys
from functools import lru_cache
from pathlib import Path

from logger import get_logger

# Source checkout: sibling package. Docker: package under /app beside this file.
sys.path.append(str(Path(__file__).resolve().parents[1]))
from starsector_glossary import Glossary, GlossaryTerm, parse_terms  # noqa: E402

log = get_logger()


class GlossaryLoader:
    def __init__(self, path: Path, *, virtual=False):
        self.path = path
        self.virtual = virtual
        self.current = Glossary([])
        self._stamp = None

    def load(self):
        try:
            stat = self.path.stat()
            stamp = stat.st_mtime_ns, stat.st_size, stat.st_ino
            if stamp != self._stamp:
                raw = self.path.read_bytes()
                # Remember rejected generations too, so a bad file isn't parsed on every request.
                self._stamp = stamp
                terms = parse_terms(json.loads(raw), virtual=self.virtual, skip_blank=True)
                if not terms:
                    raise ValueError("空术语表")
                self.current = Glossary(terms)
                log.info(f"loaded glossary: {len(terms)} terms from {self.path}")
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning(f"keeping previous glossary: {self.path} ({type(exc).__name__})")
        return self.current

    def find_matches(self, text: str) -> list[GlossaryTerm]:
        return self.load().find_matches(text)

    build_system_message = staticmethod(Glossary.build_system_message)


class LayeredGlossary:
    def __init__(self, human: Path, virtual: Path | None = None):
        self.human = GlossaryLoader(human)
        self.virtual = GlossaryLoader(virtual, virtual=True) if virtual else None

    def find_matches(self, text: str) -> list[GlossaryTerm]:
        return self.human.load().find_matches(text, self.virtual.load() if self.virtual else None)

    build_system_message = staticmethod(Glossary.build_system_message)


@lru_cache
def make_glossary_loader(directory: Path, filename: str, virtual: str | None = None) -> LayeredGlossary:
    return LayeredGlossary(directory / filename, directory / virtual if virtual else None)
