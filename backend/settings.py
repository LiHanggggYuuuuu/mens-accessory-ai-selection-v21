from dataclasses import dataclass
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    source_root: Path
    web_root: Path

    @classmethod
    def load(cls):
        source = ROOT.parents[1] if ROOT.parent.name == '.worktrees' else ROOT
        return cls(Path(os.environ.get('SELECTION_SOURCE_ROOT', source)).resolve(),
                   Path(os.environ.get('SELECTION_WEB_ROOT', ROOT / 'data/web')).resolve())

    @property
    def db(self):
        return self.web_root / 'web.db'

