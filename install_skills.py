"""Install/update this project's personal Qwen Code skills without clobbering user edits."""
import hashlib
from pathlib import Path
import sys


def install(root):
    skipped = []
    for src in sorted(Path(__file__).resolve().parent.glob('.qwen/skills/yt-*/SKILL.md')):
        dest = root / src.parent.name
        dest.mkdir(parents=True,exist_ok=True)
        target, marker = dest/'SKILL.md', dest/'.youtube-research.sha256'
        content = src.read_bytes()
        if target.exists() and target.read_bytes()!=content:
            if not marker.exists() or marker.read_text().strip()!=hashlib.sha256(target.read_bytes()).hexdigest():
                skipped.append(str(target))
                print('Сохранены локальные изменения',target)
                continue
        target.write_bytes(content)
        marker.write_text(hashlib.sha256(content).hexdigest(),encoding='ascii')
        print('OK',target)
    return skipped


if __name__=='__main__':
    sys.exit(bool(install(Path.home()/'.qwen'/'skills')))
