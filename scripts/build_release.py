"""Build a deterministic text-only ZIP, excluding local Git and runtime state."""
from pathlib import Path
import argparse
import json
import sys
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import install


def build(output: Path | None = None) -> dict:
    files=install.inventory(ROOT)
    manifest={'format':'obsidian-wiki-kit-release-v1','version':install.VERSION,'files':files}
    (ROOT/'release-manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n',encoding='utf-8',newline='\n')
    install.verify(ROOT)
    result={'version':install.VERSION,'files':len(files)}
    if output:
        if output==ROOT or ROOT in output.parents:
            raise ValueError('Archive output must be outside the source root')
        output.mkdir(parents=True,exist_ok=True)
        archive=output/f'obsidian-wiki-kit-{install.VERSION}.zip'
        if archive.exists():
            raise FileExistsError('Release archives are immutable; choose a new output directory')
        with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_DEFLATED) as z:
            for rel in sorted([*files,'release-manifest.json']):
                info=zipfile.ZipInfo(f'obsidian-wiki-kit-{install.VERSION}/{rel}',date_time=(2026,1,1,0,0,0))
                info.compress_type=zipfile.ZIP_DEFLATED
                info.external_attr=0o100644<<16
                z.writestr(info,(ROOT/install.relative(rel)).read_bytes())
        result.update(archive=str(archive),sha256=install.sha(archive.read_bytes()),bytes=archive.stat().st_size)
        (output/'SHA256SUMS.txt').write_text(result['sha256']+'  '+archive.name+'\n',encoding='ascii')
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--out-dir',type=Path)
    a=p.parse_args();print(json.dumps(build(a.out_dir),ensure_ascii=False,indent=2))
